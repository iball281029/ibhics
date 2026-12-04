const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('ibhics/manager/static/app.js', 'utf8');
const elements = new Map();
const state = {pools: [], containers: [], vms: [], networks: [], targets: []};
const context = vm.createContext({
  state, TARGET_TYPES:{}, poolChoiceText:p=>p.name, nodeLabel:n=>n, esc: s => String(s ?? ''),
  $: key => { if (!elements.has(key)) elements.set(key, {}); return elements.get(key); },
  computeMembers: () => [{name:'one', healthy:true}, {name:'two', healthy:true}],
  isAdmin: () => true, canOperate: () => true,
  avatar: () => '', vlanId: n => n.vlan || 1,
  importForm: {elements:{pool:{value:'data'}}},
  nw: {}, nwRule: r => r, nwRules: () => [], nwEnds: () => [],
  nwSafeBanner: () => {}, nwDrawPolicy: () => {}, requestAnimationFrame: () => {},
});
function extract(start, end) {
  vm.runInContext(source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start))), context);
}
extract('function protectionFreeSpace(', 'async function protectionOverview(');
const usage = (node, scope, extra={}) => ({node, capacity_scope:scope, used_bytes:0, free_bytes:100, filesystem_free_bytes:100, ...extra});
assert.equal(context.protectionFreeSpace([usage('one',52,{storage_id:'nfs:data'}), usage('two',53,{storage_id:'nfs:data'})]), 100);
assert.equal(context.protectionFreeSpace([usage('one',52), usage('two',53)]), 200);
assert.equal(context.protectionFreeSpace([usage('one',52), usage('one',52)]), 100);
const quota = {storage_id:'nfs:data', quota_bytes:60, free_bytes:60, filesystem_free_bytes:100};
assert.equal(context.protectionFreeSpace([usage('one',52,{...quota,repository_id:'repo'}),usage('two',53,{...quota,repository_id:'repo'})]),60);
assert.equal(context.protectionFreeSpace([usage('one',52,{...quota,repository_id:'a'}),usage('two',53,{...quota,repository_id:'b'})]),100);
// RenderTargets must use the same filesystem-aware free-space calculation.
extract('function renderTargets(', 'function renderProtectionTimeline(');
Object.assign(context, {
  protection:{usage:new Map([['repo',[usage('one',52,{storage_id:'nfs:data'}),usage('two',53,{storage_id:'nfs:data'})]]])},
  size:n => `${n} bytes`, isAdmin:()=>false,
});
state.targets = [{name:'repo',type:'local',settings:{}}];
context.renderTargets();
assert.match(elements.get('#targets').innerHTML, /100 bytes/);
assert.doesNotMatch(elements.get('#targets').innerHTML, /200 bytes/);
extract('function importPlacementNode(', 'function importNodes(');
extract('function importCapacity(', 'function importTargetPools(');
const chosen = [{name:'a',disks_gb:[30]}, {name:'b',disks_gb:[30]}];
context.importChosen = () => chosen;
context.importTarget = v => ({node:v.name === 'a' ? 'one' : 'two',pool:'data',disks:[{pool:'data',size_gb:30}]});
const pool = (node, shared=true) => ({node,name:'data',active:true,available_gb:100,storage_id:shared ? 'nfs:data' : `local:${node}:data`});
state.pools = [pool('one'),pool('two')];
assert.equal(context.importCapacity().insufficient,true); // 60 + 60 on one filesystem
assert.equal((elements.get('#import-capacity').innerHTML.match(/<meter/g)||[]).length,1);
state.pools = [pool('one',false),pool('two',false)];
assert.equal(context.importCapacity().insufficient,false);
assert.equal((elements.get('#import-capacity').innerHTML.match(/<meter/g)||[]).length,2);
state.pools = state.pools.map(({storage_id,...p})=>p); // old manager fallback
assert.equal(context.importCapacity().insufficient,false);
chosen.pop(); // Single local node remains unchanged.
assert.equal(context.importCapacity().insufficient,false);
chosen.push({name:'b',disks_gb:[30]});
state.pools = [pool('one')];
assert.equal(context.importCapacity().invalid,true);
extract('function networkImpact(', '$("#networks").addEventListener(');
extract('function renderNetworkStudio(', 'function nwDrawPolicy(');
context.isAdmin=()=>true;
state.networks=[{name:'ctnet',vlan:18,nodes:['one','two']}];
for (const container of [
  {name:'ct',network:'ctnet',node:'one'},
  {name:'ct',network:'default',node:'two',nics:[{network:'ctnet'}]},
]) {
  state.containers=[container];
  assert.equal(context.networkContainerCount('ctnet'),1);
  context.renderNetworks();
  assert.match(elements.get('#networks').innerHTML,/data-net-del="ctnet" disabled/);
  context.renderNetworkStudio();
  const html=elements.get('#nw-switch-cards').innerHTML;
  assert.doesNotMatch(html,/data-sw-edit="ctnet" disabled/);
  assert.match(html,/data-sw-del="ctnet" disabled/);
}
state.containers=[];
context.renderNetworkStudio();
assert.doesNotMatch(elements.get('#nw-switch-cards').innerHTML,/data-sw-(edit|del)="ctnet" disabled/);
console.log('Repository free space, import storage budgets, container network controls passed');

// The targets API supplies runtime effective sharing even for a persisted local target.
extract('function ctRestorePools(', '$("#ct-restore-form select[name=node]").addEventListener');
Object.assign(context, {
  load: async () => {},
  api: async () => ({members:[
    {name:'one',role:'compute',healthy:true},
    {name:'two',role:'compute',healthy:true},
  ]}),
  openDialog: () => {}, when: value => value,
});
elements.set('#ct-restore-form', {elements:{node:{value:'two'},pool:{value:'data'}}});
(async () => {
  const point = {id:'ct@20260101T000000Z',node:'one',vm_name:'ct',created:'today'};
  state.targets = [{name:'repo',type:'local',shared:true}];
  await context.openCtRestore(point, 'repo');
  assert.match(elements.get('#ct-restore-form').elements.node.innerHTML, /value="two"/);
  state.targets[0].shared = false;
  await context.openCtRestore(point, 'repo');
  assert.match(elements.get('#ct-restore-form').elements.node.innerHTML, /value="one"/);
  assert.doesNotMatch(elements.get('#ct-restore-form').elements.node.innerHTML, /value="two"/);
  console.log('Container restore picker honors effective shared targets and local source constraints');
})().catch(error => { console.error(error); process.exitCode = 1; });
