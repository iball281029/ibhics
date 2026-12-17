import assert from 'node:assert/strict';
import {THREE,models,materials,disposeObject,dataCore,panelTower} from '../ibhics/manager/static/scene-kit.js';
import {buildCompute,buildNetwork,networkColumns,towerList,buildStorage,projectedBounds,overlap,cameraForAspect,computeLayout,VIEWS} from '../ibhics/manager/static/home-hero3d.js';
import {buildLoginScene} from '../ibhics/manager/static/login-scene.js';
const model={cluster:{members:[0,1,2].map(i=>({name:`node-${i}`,role:'compute',healthy:i!==1}))},vms:Array.from({length:8},(_,i)=>({name:'Development-workspace-'+i,os_type:i%2?'windows':'linux',state:i===7?'stopped':'running'})),networks:[0,1,2,3].map(i=>({name:'Production '+i,vlan:i*10}))};
for(const [name,build] of Object.entries(models)){
 const object=build({name:'Long-VM-name-123456789',title:'Production',subtitle:'VLAN 20',open:true});
 const bounds=new THREE.Box3().setFromObject(object);
 assert(!bounds.isEmpty(),name+' has geometry');
 assert([...bounds.min.toArray(),...bounds.max.toArray()].every(Number.isFinite),name+' bounds finite');
 object.traverse(o=>{if(o.geometry){for(const n of o.geometry.attributes.position.array)assert(Number.isFinite(n),name+' vertex finite');}});
 disposeObject(object);
}
for(const make of Object.values(materials))make().dispose();
assert.deepEqual(computeLayout(),computeLayout());
const scene=buildCompute(model);assert.equal(scene.userData.cubes.length,4);
for(const aspect of [1,1.4,2]){
 const camera=cameraForAspect(aspect,VIEWS.compute), bounds=projectedBounds(scene,camera);
 assert(bounds.minX>=-1&&bounds.maxX<=1&&bounds.minY>=-1&&bounds.maxY<=1&&bounds.minZ>=-1&&bounds.maxZ<=1,`scene fits at ${aspect}: ${JSON.stringify(bounds)}`);
 const boxes=scene.userData.cubes.map(c=>projectedBounds(c,camera));
 for(let i=0;i<boxes.length;i++)for(let j=i+1;j<boxes.length;j++)assert(overlap(boxes[i],boxes[j])<=.2,`VM overlap ${i}/${j} at ${aspect}: ${overlap(boxes[i],boxes[j])}`);
 const hardware=projectedBounds(scene.userData.hardware,camera);
 for(const box of boxes)assert(overlap(box,hardware)<=.45,`VM does not hide server ${overlap(box,hardware)}`);
}
disposeObject(scene);// The data core shows real networks, nodes and VMs, and stays readable when there are many.
const wide={...model,vms:model.vms.map((v,i)=>({...v,nics:[{network:`Production ${i%2}`}]}))};
assert.deepEqual(networkColumns(wide).map(c=>[c.title,c.rows.length]),[['Production 0',4],['Production 1',4],['Production 2',0],['Production 3',0]]);
assert.equal(networkColumns({networks:Array.from({length:9},(_,i)=>({name:'n'+i}))}).at(-1).title,'+6');
assert.equal(networkColumns({})[0].title,'No networks yet');
assert.deepEqual(towerList({...model,summaries:{'node-0':{cpu_percent:40,memory_used_mb:1,memory_mb:4}}})[0].meters,[{label:'CPU',value:.4},{label:'Memory',value:.25}]);
assert.equal(towerList(model)[1].status,'Offline');
assert.equal(towerList({cluster:{members:Array.from({length:7},(_,i)=>({name:'n'+i,role:'compute',healthy:true}))}}).at(-1).name,'+4 nodes');
const network=buildNetwork(wide);assert(network.getObjectByName('reflection'));assert(new THREE.Box3().setFromObject(network).min.toArray().every(Number.isFinite));disposeObject(network);
for(const pools of [[],[{name:'virtualstorage',shared:true,allocation_gb:10,capacity_gb:100}],[{name:'default',allocation_gb:5,capacity_gb:50}]]){
 const storage=buildStorage({...model,pools,totals:{used:5,cap:50}});
 // The cluster has one tank however many pools or nodes exist.
 assert.equal(storage.children.filter(o=>o.name==='poolTank').length,1);
 assert.equal(storage.children.filter(o=>o.name==='diskShelf').length,3);
 disposeObject(storage);
}
console.log('All kit models, finite geometry, camera fit and VM separation passed.');

// Public login variants retain finite geometry and a reflected, generic composition.
const emblem=dataCore({emblem:true});assert.equal(emblem.userData.emblem,true);disposeObject(emblem);
for(const kind of ['compute','storage','network','protection']){
 const tower=panelTower({name:kind,status:'Public illustration',kind});
 assert.equal(tower.userData.kind,kind);
 const bounds=new THREE.Box3().setFromObject(tower);assert(!bounds.isEmpty());
 assert([...bounds.min.toArray(),...bounds.max.toArray()].every(Number.isFinite));disposeObject(tower);
}
const login=buildLoginScene();assert(login.getObjectByName('reflection'));
const towers=[];login.traverse(o=>{if(o.name==='panelTower'&&o.userData.kind)towers.push(o.userData.kind);});
assert.deepEqual(towers,['compute','storage','network','protection']);
assert(login.getObjectByName('dataCore').userData.emblem);disposeObject(login);
// Exercise the texture drawing paths too: geometry-only Node checks skip canvas callbacks.
const ink=[];let paths=0;
const context=new Proxy({
 createLinearGradient:()=>({addColorStop(){}}),
 measureText:text=>({width:String(text).length*8}),
 fillText(text){ink.push({text,color:this.fillStyle});},
 fill(path){if(path instanceof Path2D)paths++;}
},{get:(target,key)=>key in target?target[key]:()=>{}});
globalThis.document={createElement:()=>({getContext:()=>context})};
globalThis.Path2D=class {constructor(path){this.path=path;}};
const branded=dataCore({emblem:true});assert.equal(paths,4);
assert(ink.some(i=>i.text==='ibHiCS'));assert(!ink.some(i=>/VIRTUAL SWITCH|No VMs/.test(i.text)));disposeObject(branded);
for(const kind of ['compute','storage','network','protection']){
 ink.length=0;const panel=panelTower({name:kind,status:'Generic description',kind});
 assert(ink.some(i=>i.text===kind));
 assert(ink.some(i=>i.text==='Generic description'&&i.color==='#cce9f8'));
 disposeObject(panel);
}
ink.length=0;const legacy=panelTower({status:'Online'});
assert(ink.some(i=>i.text==='Online'&&i.color==='#8ef3ca'));disposeObject(legacy);
// Legacy node signage still draws with the same status palette.
const oldNode=models.nodeServer({name:'Existing node',status:'Online'});disposeObject(oldNode);
delete globalThis.document;delete globalThis.Path2D;
