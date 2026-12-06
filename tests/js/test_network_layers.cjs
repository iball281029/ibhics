const assert = require('node:assert/strict');
const {layerLayout} = require('../../ibhics/manager/static/network-core.js');
const networks = [{name:'vlan20',vlan:20},{name:'empty',vlan:30},{name:'vlan2',vlan:2},{name:'default',vlan:99}];
const vms = [
  {uuid:'b',name:'Beta',state:'stopped',ips:['10.20.0.2'],nics:[{network:'default'},{network:'vlan20'},{network:'vlan20'}]},
  {uuid:'z',name:'Zulu',state:'running',ips:['10.20.0.3'],nics:[{network:'vlan20'}]},
  {uuid:'a',name:'Alpha',state:'running',ips:['10.2.0.4'],nics:[{network:'vlan20'},{network:'vlan2'}]},
  {uuid:'none',name:'No NIC',state:'stopped'}
];
const before=JSON.stringify({networks,vms});
const zones=layerLayout(networks,vms);
assert.deepEqual(zones.map(z=>z.network.name),['default','vlan2','vlan20','empty']);
assert.deepEqual(zones[2].cards.map(c=>c.vm.name),['Alpha','Zulu','Beta']);
assert.deepEqual(zones.map(z=>[z.running,z.stopped,z.total]),[[0,1,1],[1,0,1],[2,1,3],[0,0,0]]);
assert.equal(zones[2].cards.filter(c=>c.vm.uuid==='b').length,1);
assert.equal(zones[2].cards[2].ghost,true);
assert.equal(zones[2].cards[2].nicIndex,2);
assert.equal(zones[2].cards[0].ghost,false);
assert.equal(zones[2].cards[0].nicIndex,1);
const running=layerLayout(networks,vms,{stopped:false});
assert(running.flatMap(z=>z.cards).every(c=>c.vm.state==='running'));
assert.equal(running[2].stopped,1,'counts retain hidden stopped members');
assert.equal(running[2].matched,2);
assert.equal(running[2].filtered,true);
assert.deepEqual(layerLayout(networks,vms,{query:' aLpHa '}).map(z=>z.matched),[0,1,1,0]);
assert.deepEqual(layerLayout(networks,vms,{query:'10.20.0.2'}).map(z=>z.matched),[1,0,1,0]);
assert.equal(layerLayout(networks,vms,{stopped:false,query:'10.20.0.2'}).reduce((n,z)=>n+z.matched,0),0);
assert.equal(layerLayout(networks,vms,{query:'unmatched'}).flatMap(z=>z.cards).length,0);
assert.equal(zones[3].cards.length,0);
assert.deepEqual(layerLayout([],vms),[]);
assert.equal(JSON.stringify({networks,vms}),before,'pure layout preserves inventory');
const many=Array.from({length:200},(_,i)=>({uuid:String(i),name:'VM '+i,state:'running',nics:[{network:'default'}]}));
assert.equal(layerLayout(networks,many)[0].cards.length,200);
console.log('Layers: ordering, multi-NIC deduplication/index, counts, stopped filter, name/IP search, empty and 200-VM inventory passed');
