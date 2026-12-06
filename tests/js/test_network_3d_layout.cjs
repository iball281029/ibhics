const assert = require('node:assert/strict');
const core = require('../../ibhics/manager/static/network-core.js');
const networks = [{name:'vlan20',vlan:20},{name:'default',vlan:99},{name:'vlan2',vlan:2},{name:'empty',vlan:30}];
const vms = Array.from({length:200},(_,i)=>({uuid:String(i),state:i%4?'running':'stopped',nics:[{network:'default'}]}));
vms[0].nics.push({network:'vlan20'},{network:'vlan20'});
const before = JSON.stringify({networks,vms});
const zones = core.dioramaLayout(networks,vms);
const order = zones.map((z,i)=>({...z,name:networks[i].name})).sort((a,b)=>a.y-b.y);
assert.deepEqual(order.map(z=>z.name),['default','vlan2','vlan20','empty']);
assert.equal(order[0].y,0);
assert(order.every((z,i)=>i===0||z.y-order[i-1].y>=10));
assert(zones.every(z=>z.x===0&&z.z===0),'floors share a center');
assert(zones[1].w>zones[0].w&&zones[1].d>zones[0].d,'floor grows with membership');
assert.equal(zones[1].slots.length,200);
assert.equal(zones[0].slots.length,1,'duplicate secondary NIC shares one ghost');
assert(zones[0].slots[0].ghost);
for(const [i,z] of zones.entries()){
  assert.equal(core.zoneAt(zones,{x:0,y:z.y,z:0}),i,'floor surface resolves by height');
  assert.equal(core.zoneAt(zones,{x:0,y:z.y+.76,z:0}),i,'VM base resolves by height');
  assert.equal(core.zoneAt(zones,{x:z.w/2+1,y:z.y,z:0}),-1);
  assert.equal(core.zoneAt(zones,{x:0,y:z.y+4,z:0}),-1,'space between floors is not a drop target');
  for(const [j,p] of z.slots.entries()){
    assert.deepEqual(core.clampSlot(p,z),{x:p.x,z:p.z});
    assert(z.slots.slice(j+1).every(q=>Math.hypot(p.x-q.x,p.z-q.z)>=6.7),'grid slots stay separated');
  }
}
assert.equal(core.zoneAt(zones,{x:0,z:0}),-1,'ambiguous x/z cannot select a floor');
assert.equal(core.dioramaLayout(networks,vms,false)[1].slots.length,150);
assert.deepEqual(core.dioramaLayout([],vms),[]);
assert.equal(JSON.stringify({networks,vms}),before,'layout preserves inventory');
console.log('3D floor ordering, height-aware hit testing, 200-VM grid, sizing, ghost deduplication and stopped filter passed');
