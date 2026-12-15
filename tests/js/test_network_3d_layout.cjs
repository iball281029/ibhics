const assert = require('node:assert/strict');
const core = require('../../ibhics/manager/static/network-core.js');
const vm=(i,network='default')=>({uuid:String(i),name:'application-'+i,ips:['172.16.12.'+(90+i)],state:i%4?'running':'stopped',nics:[{network}]});
const sectorsApart=(a,b)=>a.arc.a1<b.arc.a0||b.arc.a1<a.arc.a0;
const separated=(a,b)=>Math.abs(a.x-b.x)>=(a.w+b.w)/2 || Math.abs(a.z-b.z)>=(a.d+b.d)/2;
for(const [count,members] of [[3,8],[12,24],[1,40],[3,0]]){
  const networks=Array.from({length:count},(_,i)=>({name:i?'vlan'+i:'default',vlan:i+1}));
  const vms=Array.from({length:members},(_,i)=>vm(i,count===12?networks[i%count].name:'default'));
  const before=JSON.stringify({networks,vms}),zones=core.dioramaLayout(networks,vms);
  zones.forEach((z,i)=>{
    zones.slice(i+1).forEach(q=>assert(sectorsApart(z,q),'network sectors never overlap'));
    assert.equal(core.zoneAt(zones,{x:z.x,y:z.y+.76,z:z.z}),i);
    assert.equal(core.zoneAt(zones,{x:z.x,y:z.y+4,z:z.z}),-1);
    assert.equal(z.dense,z.slots.length>12);
    z.slots.forEach((p,j)=>{
      assert.deepEqual(core.clampSlot(p,z),{x:p.x,z:p.z});
      z.slots.slice(j+1).forEach(q=>assert(Math.hypot(p.x-q.x,p.z-q.z)>=8.8,'computers never touch'));
    });
    const arranged=core.arrangedSlots(z,Object.fromEntries(z.slots.map(s=>[s.uuid+':'+networks[i].name,{x:1e9,z:1e9}])),networks[i].name);
    assert.equal(new Set(arranged.map(s=>s.x+','+s.z)).size,arranged.length,'stale colliding arrangements use free cells');
    if(!z.slots.length)assert((z.arc.a1-z.arc.a0)*z.arc.r1<=20,'empty sector stays compact');
  });
  for(const n of [1,3,8]){
    const nodes=core.nodeLayout(Array.from({length:n},(_,i)=>'node-'+i),zones);
    nodes.forEach((a,i)=>{nodes.slice(i+1).forEach(b=>assert(separated(a,b),'node caption lanes'));zones.forEach(b=>assert.equal(core.zoneAt([b],{x:a.x,y:b.y+.76,z:a.z}),-1,'nodes clear networks'));});
  }
  assert.equal(JSON.stringify({networks,vms}),before,'pure layout preserves input');
}
const networks=[{name:'default'},{name:'secondary'}],vms=[vm(1)];vms[0].nics.push({network:'secondary'},{network:'secondary'});
assert.equal(core.dioramaLayout(networks,vms)[1].slots.length,1,'duplicate NICs create one ghost');
assert(core.dioramaLayout(networks,vms)[1].slots[0].ghost);
assert.equal(core.dioramaLayout(networks,[vm(0)],false)[0].slots.length,0,'stopped filter');
assert.equal(core.zoneAt([],{x:0,z:0}),-1);
assert.deepEqual(core.dioramaLayout([],[]),[]);
console.log('Network footprints: 8 VMs + 2 empty, 12 VLANs, 40 VMs, 8 nodes, zero VMs, saved positions and NIC deduplication passed');
