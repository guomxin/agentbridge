import test from 'node:test';
import assert from 'node:assert/strict';
import {createDocument} from './workspace_dom_fixture.mjs';
import {createLifecycle} from '../agentbridge/workspace/static/workspace_lifecycle.mjs';
import {createNotifications} from '../agentbridge/workspace/static/workspace_notifications.mjs';
import {workspaceViewPath} from '../agentbridge/workspace/static/workspace_request.mjs';

const log = {id:'1'.repeat(64), at:'2026-12-12T05:57:02Z', kind:'log', read:false};
const digest = {...log, id:'2'.repeat(64), kind:'digest'};
const watch = {...log, id:'3'.repeat(64), kind:'watch', title:'<img>审批', watchId:'w'};
const data = (...items) => ({items, hasMore:false});

function fixture(t, respond, navigate = async () => true) {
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
  const controller = createNotifications({document, $, navigate, toast(){}, request:(path,scope,options) => {
    assert.ok(scope.current());
    calls.push({path,...options});
    return respond(options.body?.ids);
  }});
  return {node, calls, controller, start:() => controller.start(root), click:name=>node(name).events.click(),
    rows:node('list').children, panel};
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
