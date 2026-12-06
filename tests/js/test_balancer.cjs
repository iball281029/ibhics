const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('ibhics/manager/static/app.js', 'utf8');
const box = {};
const permissions = new Set(['cluster', 'replication']);
const calls = [];
const listeners = {};
const status = {
  settings: {mode:'suggest', sensitivity:'medium', no_move:[], keep_apart:[{id:'r1', name:'Separate <services>', vms:['u1','u2']}]},
  nodes: {node1:{cpu:80, mem:25, load:80, samples:15}, node2:{cpu:20, mem:10, load:20, samples:15}},
  recommendation: {id:'rec1', uuid:'u1', vm:'web<01>', from:'node1', to:'node2', reason:'Moving web<01> evens them out.'},
  reason:'', events:[{at:'2026-12-06', vm:'web<01>', from:'node1', to:'node2', ok:false, error:'<unsafe>'}],
};
const state = {balance:status, vms:[{uuid:'u1',name:'web<01>'},{uuid:'u2',name:'db01'}]};
const context = vm.createContext({
  state, esc:s=>String(s ?? '').replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]),
  enc:encodeURIComponent, nodeLabel:n=>n, when:s=>s, canManage:area=>permissions.has(area),
  clusterHAVMs:()=>state.vms,
  $: selector => selector === '#page-cluster' ? {addEventListener:(name,fn)=>{listeners[name]=fn}} : box,
  api: async (path,options={}) => {
    calls.push({path,options});
    if (options.method === 'PUT') Object.assign(status.settings, JSON.parse(options.body));
    return status;
  },
  post:async(path,body)=>{calls.push({path,body})}, renderCluster:()=>{}, toast:()=>{}, fail:error=>{throw error},
});
vm.runInContext(source.slice(source.indexOf('let clusterBalanceOpen = false;'), source.indexOf('// How many servers may fail')), context);
vm.runInContext('clusterBalanceOpen=true; renderClusterBalance();', context);
assert.equal(box.hidden, false);
assert.match(box.innerHTML, /data-balance-apply="rec1"/);
assert.match(box.innerHTML, /CPU 80%/);
assert.match(box.innerHTML, /width:80%/);
assert.match(box.innerHTML, /Separate &lt;services&gt;/);
assert.match(box.innerHTML, /&lt;unsafe&gt;/);
assert.doesNotMatch(box.innerHTML, /web<01>|<unsafe>/);
assert.equal((box.innerHTML.match(/name="vm"/g)||[]).length, 2);
assert.match(box.innerHTML, /aria-pressed="true"[^>]*>Suggest/);
permissions.clear();
context.renderClusterBalance();
assert.doesNotMatch(box.innerHTML, /data-balance-apply|data-balance-delete|balance-rule-form/);
assert.match(box.innerHTML, /disabled>Auto/);
permissions.add('replication');
context.renderClusterBalance();
assert.match(box.innerHTML, /data-balance-apply/);
assert.doesNotMatch(box.innerHTML, /balance-rule-form/);
const start = source.indexOf('$("#page-cluster").addEventListener("click", async (e) => {\n  const setting');
vm.runInContext(source.slice(start,source.indexOf('$("#cluster-copy-key").addEventListener', start)), context);
(async () => {
  const setting = {dataset:{balanceSetting:'sensitivity',value:'high'}};
  await listeners.click({target:{closest:s=>s==='[data-balance-setting]'?setting:null}});
  assert.equal(calls[0].path, '/balance');
  assert.deepEqual(JSON.parse(calls[0].options.body), {sensitivity:'high'});
  assert.equal(state.balance.settings.sensitivity, 'high');
  const apply = {dataset:{balanceApply:'rec1'}};
  await listeners.click({target:{closest:s=>s==='[data-balance-apply]'?apply:null}});
  assert.equal(calls[2].path, '/balance/apply');
  assert.equal(calls[2].body.id, 'rec1');
  console.log('Auto balance panel, escaping, permissions and API controls passed');
})().catch(error=>{console.error(error);process.exitCode=1});
