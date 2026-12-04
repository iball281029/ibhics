const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const StorageView = require('../../ibhics/manager/static/storage-view.js');
const src = fs.readFileSync('ibhics/manager/static/app.js', 'utf8');
const shared = node => ({node, name:'shared', active:true, scope:'shared', storage_id:'nfs:nas:/data'});
const local = node => ({node, name:'local', active:true, scope:'local', storage_id:`local:${node}:local`});
const state = {pools:[shared('one'), shared('two'), local('one'), local('two')], cluster:{members:[{name:'one',local:true,healthy:true},{name:'two',healthy:true}]}};
const select = {value:''};
const form = {elements:{node:select,pool:{value:''}}};
const label = {};
const context = vm.createContext({state,StorageView,computeMembers:()=>state.cluster.members,esc:String,nodeOptionText:n=>n,
  $:key=>key==='#deploy-form'?form:label});
function extract(start,end) { vm.runInContext(src.slice(src.indexOf(start),src.indexOf(end,src.indexOf(start))),context); }
extract('function deployPlacement(', 'function openDeploy(');
const source = {node:'one',disks:[{pool:'shared'}]};
context.syncDeployNode(source);
assert.match(select.innerHTML,/Automatic/);
assert.match(select.innerHTML,/two/);
assert.equal(label.hidden,false);
form.elements.pool.value='local';context.syncDeployNode(source);
assert.equal(label.hidden,true);
assert.doesNotMatch(select.innerHTML,/Automatic|two/);
assert.equal(context.deployPlacement({node:'one',disks:[{pool:'shared'},{pool:'local'}]},'').shared,false);
assert.equal(context.deployPlacement({node:'one',disks:[{pool:'local'}]},'shared',true).shared,false);
assert.equal(context.deployPlacement({node:'one',disks:[{pool:'local'}]},'shared',false).shared,true);
state.pools[1].active=false;
assert.equal(context.deployPlacement(source,'shared').nodes.join(','),'one');
state.pools[1].active=true;state.cluster.members[1].maintenance=true;
assert.equal(context.deployPlacement(source,'shared').nodes.join(','),'one');
state.cluster.members[1].maintenance=false;
extract('function importPlacementNode(', 'function importTarget(vm)');
extract('function importOptions(', 'function renderImportTargets(');
assert.match(context.importNodeOptions({staged_nodes:['one','two']},''),/Automatic/);
assert.doesNotMatch(context.importNodeOptions({staged_nodes:['one']},'one'),/Automatic|two/);
const target={node:'',disks:[{pool:'shared'}]};
context.normalizeImportPlacement({staged_nodes:['one','two']},target);
assert.equal(target.node,'');
target.disks.push({pool:'local'});
context.normalizeImportPlacement({staged_nodes:['one','two']},target);
assert.equal(target.node,'one');
assert.equal(context.importPlacementNode({node:''}),'one');
// Existing destination picker stays scoped to the source's attachments and groups shared mounts once.
const pools=StorageView.forNode(state.pools,'one');
assert.equal(pools.length,2);
assert.equal(pools.filter(p=>p.shared).length,1);
assert(!pools.some(p=>p.node==='two'));
assert.match(src,/node: \(t \? t.node : f.get\("node"\)\) \|\| null/);
assert.match(src,/where: `from \$\{d.source\} → \$\{d.node\}`/);
console.log('Deploy and staged import placement controls passed');

// Physical inventory describes the original machine, whose reported running state
// must not block importing its already staged copy. Network VMs retain the guard.
context.wizard = (_id, config) => config;
context.importBatch = {source:'physical',replication:false};
context.importChosen = () => [{ref:'session',state:'running'}];
extract('const importWiz = wizard(', '$("#import-pick-vms").onchange');
vm.runInContext('importWiz.check(1)',context);
context.importBatch.source='network-source';
assert.throws(()=>vm.runInContext('importWiz.check(1)',context),/Power off/);

// Initial Automatic placement must also respect the owner of a local destination.
context.importBatch = {targets:new Map()};
context.importForm = {elements:{node:{value:''},pool:{value:'local'}}};
extract('function importTarget(vm)', 'function importNicKey');
assert.equal(context.importTarget({ref:'local-dest',staged_nodes:['one','two'],disks_gb:[1]}).node,'one');
context.importForm.elements.pool.value='shared';
assert.equal(context.importTarget({ref:'shared-dest',staged_nodes:['one','two'],disks_gb:[1]}).node,'');
