const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('ibhics/manager/static/app.js', 'utf8');
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => {resolve=yes;reject=no}); return {promise,resolve,reject}; };
const turn = () => new Promise(resolve => setImmediate(resolve));
function boot() {
  const requests = [], renders = [], gates = new Map();
  let page = 'compute';
  const state = {cluster:{members:[]}, vms:[], pools:[], summaries:{}, networks:[]};
  const context = vm.createContext({
    state, console, Promise, Map, Set, Date, location:{hash:'#compute'},
    document:{querySelector:()=>null}, $:()=>null, nw:{}, ntopo:{}, nwPointerFrom:null,
    currentPage:()=>page, canManage:()=>false, computeMembers:()=>[], enc:encodeURIComponent,
    api:path=>{ requests.push(path); return gates.has(path) ? gates.get(path).promise : Promise.resolve(path==='/vms' ? [{uuid:'one'}] : path==='/ha' ? {vms:[]} : []); },
    loadCluster:async()=>{requests.push('/cluster');}, renderTasks:()=>renders.push('tasks'),
    renderVMs:()=>renders.push('vms'),renderMoves:()=>{}, renderHome:()=>renders.push('home'),
    renderCluster:()=>renders.push('cluster'),renderClusterBalance:()=>renders.push('balance'),
    renderTemplates:()=>{},renderRecycle:()=>renders.push('recycle'),renderContainers:()=>{},
    renderPools:()=>renders.push('pools'),renderIsos:()=>{},renderVirtualStorage:async()=>{},
    fillSelects:()=>{},syncJobsPoll:()=>{},loadHomeHistory:async()=>{},
    renderAccountSecurity:async()=>{},selectTab:()=>{},
    window:{},
  });
  vm.runInContext(source.slice(source.indexOf('const loaders = {'), source.indexOf('// ---------- tasks ----------')),context);
  vm.runInContext(source.slice(source.indexOf('let pageVisit = 0;'), source.indexOf('// ---------- home ----------')),context);
  return {context,state,requests,renders,gates,go(value){page=value;context.location.hash='#'+value;vm.runInContext('++pageVisit',context);},run:code=>vm.runInContext(code,context)};
}
(async()=>{
  let b=boot(); const balance=deferred(); b.gates.set('/balance',balance);
  await b.run('load("vms")');
  assert.equal(b.state.vms.length,1);
  assert(b.requests.includes('/balance'));
  assert.equal(b.state.balance,undefined);
  b.go('cluster'); balance.resolve({settings:{mode:'auto'}}); await turn();
  assert(!b.renders.includes('balance'),'a previous page cannot redraw balance');

  b=boot(); b.go('cluster');
  await b.run('load("balance")');
  assert(b.renders.includes('balance'));
  assert(!b.renders.includes('cluster'),'balance only refreshes its own panel and tile');

  b=boot(); b.run('renderCachedPage("compute")'); assert.deepEqual(b.renders,[]);
  await b.run('load("vms", "guests", "stats", "groups", "networks", "pools", "targets", "moves", "recycle")');
  b.run('renderCachedPage("compute")'); assert(b.renders.includes('vms'));
  b.run('loaders.recycle=async()=>{throw Error("read failed")}; loaded.delete("recycle")');
  await assert.rejects(b.run('load("recycle")'));
  b.renders.length=0; b.run('renderCachedPage("recycle")'); assert.deepEqual(b.renders,[]);

  b=boot(); const tasks=deferred(), inventory=deferred();
  b.gates.set('/migrate/jobs',tasks); b.gates.set('/vms',inventory);
  const refresh=b.run('refresh("compute")'); await turn();
  assert(b.requests.includes('/vms'),'page reads start while tasks wait');
  const count=b.requests.length; await b.run('refresh("compute",true)'); assert.equal(b.requests.length,count);
  b.go('recycle'); b.go('compute'); inventory.resolve([]); tasks.resolve([]); await refresh;
  assert(!b.renders.includes('vms'),'late inventory must not repaint after navigation');

  b=boot(); b.go('storage'); const pools=deferred(); b.gates.set('/pools',pools);
  const storage=b.run('refresh("storage")'); await turn();
  assert(b.requests.includes('/storage/cache-health'),'cache health starts with pools');
  pools.resolve([]); await storage; assert(b.renders.includes('pools'));

  b=boot(); b.go('home'); const optional=deferred(); b.gates.set('/backup/targets',optional);
  const home=b.run('refresh("home")'); await turn();
  assert(b.renders.includes('home'),'home paints before optional reads finish');
  const before=b.renders.filter(r=>r==='home').length;
  optional.resolve([]); await home;
  assert(b.renders.filter(r=>r==='home').length>before);
  console.log('Nonblocking balance, cached views, parallel refresh and navigation guards passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
