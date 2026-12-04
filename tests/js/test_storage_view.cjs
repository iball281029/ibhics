const assert = require('node:assert/strict');
const {pools} = require('../../ibhics/manager/static/storage-view.js');
const local = node => ({node, name:'default', type:'dir', source:'/same/local/path', active:true, capacity_gb:20});
const shared = node => ({node, name:'virtualstorage', type:'nfs', source:'172.16.12.106:/shared', active:true, capacity_gb:6703});
const rows=[local('one'),local('two'),{...shared('one'),active:false},shared('two')];
const view=pools(rows);
assert.equal(view.length,3);
assert.equal(view.filter(p=>p.shared).length,1);
assert.equal(view[2].members.length,2);
assert.equal(view[2].node,'two'); // Browse through an active mount.
assert.equal(view.reduce((sum,p)=>sum+p.capacity_gb,0),6743);
assert.equal(rows.length,4); // Keep per-node mounts available for VM placement.
assert.equal(pools([...rows,{...shared('two'),source:'172.16.12.106:/other'}]).length,4);
console.log('Shared export grouping and capacity checks passed');

const identified = [
  {...shared('one'), storage_id:'nfs:vip:/shared', scope:'shared', active:false},
  {...shared('two'), source:'VIP:/shared/', storage_id:'nfs:vip:/shared', scope:'shared'},
  {...local('one'), storage_id:'local:one:default', scope:'local'},
  {...local('two'), storage_id:'local:two:default', scope:'local'},
];
const modern = pools(identified);
assert.equal(modern.length,3);
assert.equal(modern[0].shared,true);
assert.equal(modern[0].node,'two');
assert.equal(modern[0].members.length,2);
assert.equal(modern[0].capacity_gb,6703);
assert.deepEqual(modern.slice(1).map(p=>p.shared),[false,false]);
assert.equal(pools(identified.concat({...identified[0],storage_id:'nfs:vip:/other'})).length,4);
const localNfs = pools(identified.slice(0,2).map((p,i)=>({...p, storage_id:`local:${i}:nfs`,scope:'local'})));
assert.equal(localNfs.length,2);
assert(localNfs.every(p=>p.shared === false));
const san = identified.slice(0,2).map(p=>({...p,type:'iscsi',storage_id:'iscsi:target/0'}));
assert.equal(pools(san).length,1);
assert.equal(pools(san)[0].shared,true);
assert.equal(pools([{...shared('one'),storage_id:null,scope:null}, shared('two')]).length,1);
assert.equal(identified[0].active,false);
console.log('Storage identity grouping and legacy fallback checks passed');
