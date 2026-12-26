import test from 'node:test';
import assert from 'node:assert/strict';
import {createDocument, descendants} from './workspace_dom_fixture.mjs';
import {createLifecycle} from '../agentbridge/workspace/static/workspace_lifecycle.mjs';
import {createNotifications} from '../agentbridge/workspace/static/workspace_notifications.mjs';
import {workspaceViewPath} from '../agentbridge/workspace/static/workspace_request.mjs';

const log = {id:'1'.repeat(64), at:'2026-12-12T05:57:02Z', kind:'log', read:false};
const digest = {...log, id:'2'.repeat(64), kind:'digest'};
const watch = {...log, id:'3'.repeat(64), kind:'watch', title:'<img>审批', watchId:'w'};
const data = (...items) => ({items, hasMore:false});

function fixture(t, respond, navigate = async () => true, queryDigest) {
  const document = createDocument(), lifecycle = createLifecycle(), root = lifecycle.scope();
  t.after(() => lifecycle.dispose());
  const nodes = new Map(), calls = [];
  const $ = key => {
    if (!nodes.has(key)) nodes.set(key,document.createElement('div'));
    return nodes.get(key);
  };
  const node = name => $('#inbox-'+name), panel = node('panel');
  panel.showModal = () => { panel.open = true; };
  panel.close = () => { panel.open = false; };
  const controller = createNotifications({document, $, navigate, queryDigest, toast(){}, request:(path,scope,options) => {
    assert.ok(scope.current());
    calls.push({path,...options});
    return respond(options.body?.ids, path);
  }});
  return {node, calls, controller, start:() => controller.start(root), click:name=>node(name).events.click(),
    rows:node('list').children, panel, directory:$('#service-streams'), page:panel.children[0]};
}

test('no host-dependent route, explicit navigation and stable unread controls',async t=>{
  for (const host of ['nanobot','openclaw','pi']) assert.equal(workspaceViewPath('/api/notifications',host),'/api/notifications');
  const opened = [];
  let entries = [log,digest,watch];
  const ui = fixture(t, ids=>{
    if (ids) entries = entries.map(x=>ids.includes(x.id)?{...x,read:true}:x);
    return data(...entries);
  },async item=>{opened.push(item.kind);return item.kind !== 'digest';});
  await ui.start(); await ui.click('open');
  assert.equal(ui.node('count').textContent,'3');
  assert.match(ui.rows[0].textContent,/13:57/);
  assert.match(ui.rows[2].textContent,/<img>审批/);
  const initial = ui.rows[0];
  await ui.controller.refresh();
  assert.equal(ui.rows[0], initial);
  await ui.rows[1].events.click();
  assert.ok(ui.calls.every(x=>!x.method));
  await ui.click('open'); await ui.rows[0].events.click();
  assert.deepEqual(opened,['digest','log']);
  assert.equal(ui.calls.at(-1).csrf,true);
  assert.equal(ui.calls.at(-1).method,'POST');
  assert.deepEqual(ui.calls.at(-1).body,{ids:[log.id]});
  await ui.click('open'); await ui.click('filter');
  assert.equal(ui.rows.length,2);
  await ui.click('read');
  assert.deepEqual(ui.calls.at(-1).body,{ids:[digest.id,watch.id]});
  assert.equal(ui.rows.length,0);
  assert.equal(ui.node('count').hidden,true);
});

test('a stale read cannot undo a successful acknowledgement or repopulate a signed-out page',async t=>{
  let delay, resume;
  const ui = fixture(t,ids => ids ? data({...log,read:true},watch) : delay ? new Promise(r=>{resume=r;}) : data(log));
  await ui.start(); await ui.click('open');
  delay = true;
  const old = ui.controller.refresh();
  await ui.click('read');
  resume(data(log)); await old;
  assert.equal(ui.rows.length,2);
  assert.equal(ui.rows[0].dataset.read,'true');
  assert.equal(ui.rows[1].dataset.read,'false');
  const pending = ui.controller.refresh();
  ui.controller.reset(); resume(data(watch)); await pending;
  assert.equal(ui.rows.length,0);
  assert.equal(ui.panel.open,false);
});

test('failed reads remove the previous titles and allow a new read without any write',async t=>{
  let denied = false;
  const ui = fixture(t,()=>{if (denied) throw Error(); return data(watch);});
  await ui.start();
  denied=true; await ui.click('open');
  assert.equal(ui.rows.length,0); assert.equal(ui.node('retry').hidden,false);
  denied=false; await ui.click('retry');
  assert.equal(ui.rows.length,1);
  assert.ok(ui.calls.every(x=>!x.method));
});


test('archive and bell open a dated original without navigation or bulk read, then explicitly verify a row', async t => {
  const original = {...digest,detail:true};
  let seen = false;
  const picks = [], navigated = [];
  const ui = fixture(t, (ids, path) => {
    if (path.includes('?detail=')) return {item:{...original,text:'<script>原始文本</script>',numbers:[1,2]}};
    if (ids) seen = true;
    return data({...original,read:seen});
  }, item => navigated.push(item), (item, n) => picks.push([item.id,n]));
  await ui.start();
  await ui.directory.children[0].children[1].events.click();
  assert.ok(ui.panel.open && !seen);
  assert.equal(ui.calls.at(-1).path,'/api/notifications?feed=digest');
  await descendants(ui.page).find(n => n.className === 'inbox-row').events.click();
  assert.equal(ui.calls.at(-2).path,'/api/notifications?detail=' + original.id);
  assert.deepEqual(ui.calls.at(-1).body,{ids:[original.id],feed:'digest'});
  assert.deepEqual(navigated,[]);
  assert.match(ui.page.textContent,/2026/);
  assert.match(ui.page.textContent,/<script>原始文本/);
  assert.equal(descendants(ui.page).some(n=>n.tag==='script'),false);
  assert.ok(seen && ui.node('count').hidden);
  await descendants(ui.page).find(n=>n.textContent === '核对第 2 项').events.click();
  assert.deepEqual(picks,[[original.id,2]]);
  assert.equal(ui.page.textContent,'');
  assert.equal(ui.panel.open,false);
});

test('a closed or invalid detail cannot show a body or mark the record read', async t => {
  let resume;
  const item = {...digest,detail:true};
  const ui = fixture(t, (ids,path) => path.includes('?detail=') ? new Promise(r=>{resume=r;}) : data(item));
  await ui.start();
  for (const finish of ['close','bad id','logout']) {
    await ui.click('open');
    const work = ui.rows[0].events.click();
    if (finish==='close') ui.click('close');
    if (finish==='logout') ui.controller.reset();
    resume({item:{...item,id:finish==='bad id'? watch.id:item.id,text:'hidden text'}});
    await work;
    assert.doesNotMatch(ui.page.textContent,/hidden text/);
    assert.ok(ui.calls.every(call=>!call.method));
  }
});

test('an identity or permission change clears an already open body even after a successful refresh', async t => {
  const item = {...digest, detail:true, read:true};
  let visibility = 'old';
  const ui = fixture(t, (ids,path) => path.includes('?detail=')
    ? {item:{...item,text:'old body'},visibility} : {...data(item),visibility});
  await ui.start(); await ui.click('open'); await ui.rows[0].events.click();
  assert.match(ui.page.textContent,/old body/);
  visibility = 'new';
  await ui.controller.refresh();
  assert.equal(ui.page.textContent,'');
});

test('an inconclusive connection check is not called expired and clears on recovery', async t => {
  const item = {...log,kind:'system',system:'oa',reason:'deferred',detail:true,read:true};
  let alerts = [item];
  const ui = fixture(t, (ids,path) => path.includes('?detail=') ? {item:{...item,text:'连接待核验'}} : {...data(),alerts});
  await ui.start(); await ui.click('open');
  assert.match(ui.rows[0].textContent,/OA 连接待核验/);
  assert.doesNotMatch(ui.rows[0].textContent,/登录已失效/);
  await ui.rows[0].events.click();
  assert.match(ui.page.textContent,/连接待核验/);
  alerts = [];
  await ui.controller.refresh();
  assert.equal(ui.page.textContent,'');
  assert.equal(ui.rows.length,0);
});

test('service streams disclosure starts collapsed and surfaces total unread feed count in its summary', async t => {
  const ui = fixture(t, () => data(log, digest, {...watch, read:true}));
  await ui.start();
  const details = ui.directory.children[0];
  assert.equal(details.open, false);
  const summary = details.children[0];
  assert.match(summary.textContent, /定时与通知/);
  assert.equal(summary.children[1].textContent, '2');
  assert.equal(summary.children[1].hidden, false);
});

test('service detail page includes read-only copy full text action and stamps kind metadata on rows', async t => {
  const original = {...digest, detail:true, read:true};
  const ui = fixture(t, (_ids, path) => path.includes('?detail=')
    ? {item:{...original, text:'简报正文内容'}} : data(original));
  await ui.start();
  await ui.click('open');
  assert.equal(ui.rows[0].dataset.kind, 'digest');
  await ui.rows[0].events.click();
  const copyBtn = descendants(ui.page).find(n => n.textContent === '复制全文');
  assert.ok(copyBtn);
});

test('OA sample milestone opens as an informational bell notice and marks only itself read', async t => {
  const notice = {...log, kind:'observation', title:'普通协同审批', detail:true};
  const ui = fixture(t, (ids, path) => {
    if (path.includes('?detail=')) return {item:{...notice,text:'已积累 3 个有效样本。'}};
    if (ids) {
      assert.deepEqual(ids,[notice.id]);
      notice.read = true;
    }
    return data(notice,digest);
  }, () => assert.fail('must not navigate to a business action'));
  await ui.start(); await ui.click('open');
  assert.match(ui.rows[0].textContent,/OA 样本提醒.*普通协同审批/);
  assert.equal(ui.node('count').textContent,'2');
  await ui.rows[0].events.click();
  assert.match(ui.page.textContent,/3 个有效样本/);
  assert.deepEqual(descendants(ui.page).filter(n=>n.tag==='button').map(n=>n.textContent),
    ['返回通知中心','复制全文']);
  assert.equal(ui.node('count').textContent,'1');
  assert.deepEqual(ui.calls.at(-1).body,{ids:[notice.id]});
});
