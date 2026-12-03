const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const StorageView = require('../../ibhics/manager/static/storage-view.js');
const src = fs.readFileSync('ibhics/manager/static/app.js', 'utf8');
const fabric = fs.readFileSync('ibhics/manager/static/fabric.js', 'utf8');
const shared = (node, extra={}) => ({node,name:'virtualstorage',type:'nfs',source:'nas:/data',storage_id:'nfs:nas:/data',scope:'shared',active:true,capacity_gb:100,allocation_gb:20,available_gb:80,...extra});
const local = (node, extra={}) => ({node,name:'default',type:'disk',hybrid:true,storage_id:`local:${node}:default`,scope:'local',active:true,capacity_gb:200,allocation_gb:10,available_gb:190,...extra});
const state = {pools:[shared('one',{active:false}),shared('two'),local('one'),local('two')],vms:[],isos:[],cluster:{members:[{name:'one',local:true,display_name:'First'},{name:'two',display_name:'Second'}]}};
class Select {
  options=[];
  dataset={};
  get selectedOptions() {return this.options.filter(o=>o.selected);}
  get value() {return this.selectedOptions[0]?.value || '';}
  set value(v) {this.options.forEach(o=>o.selected=o.value === v);}
  set innerHTML(html) {
    this.html=html;
    this.options=[...html.matchAll(/<option value="([^"]*)"([^>]*)>([^<]*)<\/option>/g)].map(m=>({value:m[1],label:m[3],dataset:{node:/data-node="([^"]*)"/.exec(m[2])?.[1]},selected:/\bselected\b/.test(m[2])}));
    if(!this.options.some(o=>o.selected) && this.options[0]) this.options[0].selected=true;
  }
  get innerHTML() {return this.html;}
}
const elements=new Map([['#iso-dest',new Select()]]);
const calls=[];
const context=vm.createContext({StorageView,state,pv:{node:'two',pool:'virtualstorage'},pvDlg:{},
  $:key=>{if(!elements.has(key)) elements.set(key,{}); return elements.get(key);},
  esc:s=>String(s??''),poolText:p=>p.name,nodeLabel:n=>({one:'First',two:'Second'})[n]||n,nodeOptionText:n=>n,
  num:n=>n,pct:(used,cap)=>Math.round(used/cap*100),bar:()=>'',sizeText:n=>`${n} GB`,poolTypeText:p=>p.type,
  gbText:n=>`${n} MB`,empty:(n,s)=>s,avatar:()=>'',canOperate:()=>true,enc:encodeURIComponent,
  pvCache:()=>{},post:async(...args)=>{calls.push(args);},
});
function extract(start,end) {vm.runInContext(src.slice(src.indexOf(start),src.indexOf(end,src.indexOf(start))),context);}
extract('function fillIsoDest()', '$("#iso-dest").addEventListener');
extract('async function isoUploadUrl(', '$("#isos").addEventListener');
extract('function isoOptions(', '// Where "Upload ISO" saves:');
extract('function pvInfo()', '// A hybrid pool\'s SSD cache:');
context.fillIsoDest();
const select=elements.get('#iso-dest');
assert.equal(select.value,'two|virtualstorage');
assert.equal(select.options.filter(o=>o.value.endsWith('|virtualstorage')).length,1);
assert.match(select.innerHTML,/virtualstorage \/ iso · Shared/);
assert.doesNotMatch(select.innerHTML,/virtualstorage \/ iso · (First|Second|two)/);
assert.equal(select.options.length,4); // system + one shared + two distinct local hybrid pools
assert.match(select.innerHTML,/Local · one/);
state.isos=[{name:'install.iso',pool:'virtualstorage',node:'one',storage_id:'nfs:nas:/data',path:'/shared/iso/install.iso',size_bytes:1024}];
context.renderIsos();
assert.match(elements.get('#isos').innerHTML,/install.iso/);
assert.equal(elements.get('#iso-location').textContent,'Install media for new VMs and the CD/DVD drive, kept in virtualstorage / iso · Shared');
assert.doesNotMatch(context.isoOptions(),/First|Second/);
state.vms=[{name:'a',uuid:'a',node:'one',state:'running',disks:[{pool:'virtualstorage',size_gb:10},{pool:'default',size_gb:5}]},{name:'b',uuid:'b',node:'two',state:'running',disks:[{pool:'virtualstorage',size_gb:15},{pool:'default',size_gb:7}]}];
context.pvSummary();
assert.match(elements.get('.pv-kv').innerHTML,/All nodes \(2 attached\)/);
assert.match(elements.get('.pv-kv').innerHTML,/2 \(25 GB provisioned\)/);
assert.match(elements.get('.pv-disks').innerHTML,/First/);
assert.match(elements.get('.pv-disks').innerHTML,/Second/);
context.pv.pool='default'; context.pv.node='one'; context.pvSummary();
assert.match(elements.get('.pv-kv').innerHTML,/1 \(5 GB provisioned\)/);
assert.doesNotMatch(elements.get('.pv-disks').innerHTML,/Second/);
const cluster={members:[{name:'one',role:'compute'},{name:'two',role:'compute'},{name:'witness',role:'witness'}]};
extract('function clusterFaultTolerance(', 'function renderCluster()');
state.pools[0].active=true;
assert.equal(context.clusterFaultTolerance(cluster,state.pools,state.vms,{}).n,0); // mixed workload
const sharedVMs=state.vms.map(v=>({...v,disks:v.disks.slice(0,1)}));
assert.equal(context.clusterFaultTolerance(cluster,state.pools,sharedVMs,{}).n,1);
const sameNameLocal=state.pools.map(p=>p.node==='one'&&p.name==='virtualstorage'?{...p,scope:'local',storage_id:'local:one:virtualstorage'}:p);
assert.equal(context.clusterFaultTolerance(cluster,sameNameLocal,sharedVMs,{}).n,0);
state.pools[0].active=false;
assert.equal(context.clusterFaultTolerance(cluster,state.pools,sharedVMs,{}).n,0);
state.pools[0].active=true;
assert.equal(context.clusterFaultTolerance({...cluster,members:cluster.members.map(m=>({...m,healthy:m.name!=='two'}))},state.pools,sharedVMs,{}).n,0);
assert.equal(context.clusterFaultTolerance(cluster,state.pools,[{node:'one',disks:[]}],{}).n,0);
context.window={VirtualStorageUI:{redundancy:()=>0}};
assert.equal(context.clusterFaultTolerance(cluster,state.pools,sharedVMs,{}).n,0);
context.window.VirtualStorageUI.redundancy=()=>1;
assert.equal(context.clusterFaultTolerance(cluster,state.pools,sharedVMs,{}).n,1);
// Fabric uses the same identity for both the KPI and the data sent to the 3D scene.
vm.runInContext(fabric.slice(fabric.indexOf('  function storeDevices()'),fabric.indexOf('  const STORE_LABEL')),context);
const stores=context.storeDevices();
assert.equal(stores.length,3);
assert.equal(stores.reduce((s,p)=>s+p.cap,0),500);
assert.equal(stores.find(p=>p.kind==='vstore').nodes.size,2);
const buildStart=fabric.indexOf('    const pools = [];');
const buildEnd=fabric.indexOf('    pools.sort(',buildStart);
vm.runInContext(`function fabricPools() {${fabric.slice(buildStart,buildEnd)} return pools;}`,context);
assert.equal(context.fabricPools().length,3);
assert.equal(context.fabricPools().reduce((s,p)=>s+p.cap,0),500);
// Explicit scope overrides apparent NFS type/source, even in Fabric.
state.pools=[shared('one',{scope:'local',storage_id:'local:one:data'}),shared('two',{scope:'local',storage_id:'local:two:data'})];
assert.equal(context.storeDevices().length,2);
assert(context.storeDevices().every(p=>p.kind==='local'));
// Automatic placement exposes local owners individually, and a shared choice
// leaves placement automatic. An explicit destination still requires its mount.
extract('const poolChoiceText =', 'const poolLabel =');
extract('function resolvePoolOwner(', '$$("form").forEach((form) => {');
const poolSelect=new Select();elements.set('.pool-list',poolSelect);
const form={elements:{node:{value:''}}};
state.pools=[shared('one'),shared('two'),local('one'),local('two')];
context.fillPools(form);
assert.equal(poolSelect.options.length,3);
assert.equal(poolSelect.options.filter(o=>o.value==='virtualstorage').length,1);
assert.match(poolSelect.innerHTML,/Local · First/);
assert.match(poolSelect.innerHTML,/Local · Second/);
poolSelect.options.forEach(o=>o.selected=o.dataset.node==='two');
context.resolvePoolOwner(form);
assert.equal(form.elements.node.value,'two');
form.elements.node.value='';poolSelect.value='virtualstorage';context.resolvePoolOwner(form);
assert.equal(form.elements.node.value,'');
form.elements.node.value='two';state.pools=[shared('one'),local('two')];context.fillPools(form);
assert.equal(poolSelect.options.length,1);
assert.equal(poolSelect.options[0].value,'default');
assert.equal(StorageView.forNode([shared('one'),shared('one',{name:'alias'}),shared('two'),local('one')],'one').length,2);
assert.equal(StorageView.forNode([shared('one')],'two').length,0);
// A form without a host selector works only with the manager's accessible mounts.
context.fillPools({elements:{}});
assert.equal(poolSelect.options.length,1);
assert.equal(poolSelect.options[0].value,'virtualstorage');
assert.equal(StorageView.defaultIsoPool([shared('one'),shared('two',{name:'other',storage_id:'nfs:nas:/other',available_gb:90}),local('one')]).name,'other');
const oldShared=[shared('one'),shared('two')].map(({storage_id,scope,...p})=>p);
assert.equal(StorageView.isoPools(oldShared).length,1);
assert.equal(context.clusterFaultTolerance(cluster,oldShared,sharedVMs,{}).n,1);
// Single-node folder + hybrid keep their own capacity and the old largest-free default.
state.pools=[local('one'),local('one',{name:'folder',type:'dir',hybrid:false,storage_id:'local:one:folder',available_gb:250})];
select.options=[];context.fillIsoDest();
assert.equal(select.value,'one|folder');
assert.equal(context.storeDevices().length,2);
assert.equal(StorageView.disks(state.pools,state.vms,StorageView.groupFor(state.pools,'one','default')).length,1);
state.isos=[{name:'manager.iso',path:'/var/lib/ibhics/iso/manager.iso',node:'one',size_bytes:1024}];
select.value='';context.renderIsos();
assert.match(elements.get('#isos').innerHTML,/System disk · First/);
assert.match(context.isoOptions(),/System disk · First/);
extract('async function renamePoolDisplayName(', '$("#pools").addEventListener');
Object.assign(context,{prompt:()=> 'Central',patch:async(path,body)=>{calls.push([path,body]);return {results:[{node:'one',ok:true},{node:'two',ok:false,error:'offline'}]};},refresh:async()=>{},toast:()=>{}});
(async()=>{
  state.pools=[shared('one'),shared('two')];
  await assert.rejects(context.renamePoolDisplayName('one','virtualstorage'),/partly updated.*Second: offline/);
  assert.equal(calls.pop()[0],'/storage/nfs%3Anas%3A%2Fdata');
  state.pools=[local('one')];
  await context.renamePoolDisplayName('one','default');
  assert.equal(calls.pop()[0],'/nodes/one/pools/default');
  state.pools=[shared('one'),shared('two'),local('one')];select.options=[];
  const url=await context.isoUploadUrl({name:'vm.iso'},{closest:()=>null});
  assert.equal(url,'/api/v1/nodes/one/pools/virtualstorage/files?path=iso%2Fvm.iso');
  assert.equal(calls[0][0],'/nodes/one/pools/virtualstorage/folders');
  select.value='one|default';
  assert.match(await context.isoUploadUrl({name:'local.iso'},{}),/pools\/default\/files/);
  console.log('ISO destinations, workload disks, fault tolerance, Fabric identity and single-node checks passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
