const assert = require('node:assert/strict');
const core = require('../../ibhics/manager/static/network-core.js');
// One detector is used by every network view and guest-reported OS wins.
for (const [vm,guest,expected] of [
  [{os_type:'Windows Server 2022'},null,'windows'],
  [{guest_os:'Microsoft Windows 11'},null,'windows'],
  [{guest_os:{name:'Win10'}},null,'windows'],
  [{os_type:'linux'},null,'linux'],
  [{guest_os:'Ubuntu 24.04 LTS'},null,'linux'],
  [{os_type:'Red Hat Enterprise Linux 9'},null,'linux'],
  [{os_type:'AlmaLinux 9'},null,'linux'],
  [{os_type:'openSUSE Leap'},null,'linux'],
  [{os_type:'Windows',guest_info:{os_name:'Debian GNU/Linux 13'}},null,'linux'],
  [{os_type:'Linux',guest:{os_name:'Windows Server 2025'}},null,'windows'],
  [{os_type:'Windows'},{os_name:'Rocky Linux 9'},'linux'],
  [{os_type:'Linux'},{os_name:'FreeBSD 14'},'other'],
  [{os_type:'Windows',guest_os:'unknown'},null,'windows'],
  [{os_type:'Windows',guest_os:{os_name:'Ubuntu'}},null,'linux'],
  [{os_type:'pfSense'},null,'other'],
  [{name:'windows-linux-db'},null,'other'],
  [{guest_os:42,os_type:null},null,'other'],
  [{},null,'other']
]) assert.equal(core.detectOS(vm,guest),expected,JSON.stringify(vm));
assert.equal(core.detectOS(),'other');
console.log('Shared guest/configured OS detection checks passed');
const topNetworks=[{name:'vlan2',vlan:2},{name:'default',vlan:1},{name:'empty',vlan:3}];
const topVMs=Array.from({length:20},(_,i)=>({uuid:String(i),name:'long-name-'+i,state:i%4?'running':'stopped',nics:[{network:i%2?'vlan2':'default'}]}));
topVMs[0].nics.push({network:'vlan2'},{network:'vlan2'});
const topBefore=JSON.stringify(topVMs),topLayout=core.topViewLayout(topNetworks,topVMs);
assert.deepEqual(topLayout.map(z=>z.network.name),['default','vlan2','empty']);
assert.equal(topLayout.flatMap(z=>z.cards).filter(c=>!c.ghost).length,20);
assert.equal(topLayout[1].cards.filter(c=>c.ghost).length,1,'duplicate secondary NICs produce one ghost');
assert.equal(topLayout[2].cards.length,0);
assert(core.topViewLayout(topNetworks,topVMs,false).flatMap(z=>z.cards).every(c=>c.vm.state==='running'));
assert.equal(JSON.stringify(topVMs),topBefore,'layout never mutates inventory');
const inventory = [{uuid:'a',name:'web',nics:[{network:'native'}],ips:['10.0.1.2']},{uuid:'b',name:'db',nics:[{network:'data'},{network:'native'}],ips:['10.0.2.8']}];
const rules = [{name:'sql',action:'allow',src:'group:apps',dst:'vm:db',proto:'tcp',ports:'5432,6000-6010',enabled:true},{name:'block-data',action:'deny',src:'any',dst:'data',proto:'any',enabled:true}];
const flow={src:'web',dst:'db',proto:'tcp',port:5432};
assert.equal(core.simulate(rules,flow,inventory,{a:'apps'}).rule,'sql');
assert.equal(core.simulate(rules,{...flow,port:6005},inventory,{a:'apps'}).allowed,true);
assert.equal(core.simulate(rules,{...flow,port:6011},inventory,{a:'apps'}).allowed,false);
assert.equal(core.simulate(rules,flow,inventory,{}).index,2);
assert.equal(core.simulate([{...rules[0],enabled:false},rules[1]],flow,inventory,{a:'apps'}).allowed,false);
assert.equal(core.simulate([{...rules[0],ports:'',port:22}],{...flow,port:22},inventory,{a:'apps'}).allowed,true);
assert.equal(core.simulate([rules[1],rules[0]],flow,inventory,{a:'apps'}).allowed,false);
assert.equal(core.simulate([],flow,inventory,{}).allowed,true);
assert.equal(core.simulate([{...rules[1],dst:'10.0.2.0/24'}],{...flow,dst:'10.0.2.8'},inventory,{}).allowed,false);
// An IP endpoint is not implicitly resolved to a VM, exactly as in the backend.
assert.equal(core.simulate([rules[0]],{...flow,dst:'10.0.2.8'},inventory,{a:'apps'}).rule,'');
assert.throws(()=>core.simulate([], {...flow,src:'missing'},inventory,{}),/No VM/);
assert.equal(core.ipNumber('010.0.0.1'),null);
assert.equal(core.inCIDR('255.255.255.255','0.0.0.0/0'),true);
assert.equal(core.inCIDR('10.0.0.3','10.0.0.3/32'),true);
assert.equal(core.inCIDR('10.0.0.4','10.0.0.3/32'),false);
assert.equal(core.inCIDR('10.0.0.4','10.0.0.3/33'),false);
assert.throws(()=>core.ports('80,90-20'));
assert.throws(()=>core.ports('65536'));
for (const count of [5,20]) {
  const points=Array.from({length:count},(_,i)=>({id:i,x:160+(i%5)*145,y:180+Math.floor(i/5)*90,w:130,h:26}));
  const obstacles=points.map(p=>({x:p.x-8,y:p.y-8,w:16,h:16}));
  const placed=core.placeLabels(points,1100,650,obstacles).filter(p=>p.box);
  assert.equal(placed.length,count);
  placed.forEach((p,i)=>{assert(!obstacles.some(o=>core.overlaps(p.box,o)));placed.slice(i+1).forEach(q=>assert(!core.overlaps(p.box,q.box)));});
}
const crowded=core.placeLabels(Array.from({length:20},()=>({x:100,y:100,w:160,h:26})),250,200);
assert(crowded.some(p=>!p.box));
console.log('Network simulation and 5–20 VM label collision checks passed');

// Execute the production scene with real Three.js geometry/projection, replacing
// only WebGL and DOM APIs. This catches crowded labels in the actual single floor,
// rather than checking an unrelated grid of screen coordinates.
async function checkDiorama() {
  const THREE = await import('../../ibhics/manager/static/vendor/three/three.module.min.js');
  const fs = require('node:fs');
  const source = fs.readFileSync(require.resolve('../../ibhics/manager/static/network3d.js'), 'utf8').replace(/^import .*;$/gm, '');
  class Element {
    constructor() { this.children=[]; this.style={setProperty(k,v){this[k]=v;}}; this.hidden=false; this.checked=true; this.clientWidth=1114; this.clientHeight=700; this.width=1114; this.height=700; this.textContent=''; this.events={}; this.attributes={}; this.classes=new Set(['active']); this.classList={contains:c=>this.classes.has(c),add:c=>this.classes.add(c),remove:c=>this.classes.delete(c),toggle:(c,force)=>{const add=force===undefined?!this.classes.has(c):force;if(add)this.classes.add(c);else this.classes.delete(c);return add;}}; }
    append(...items) { this.children.push(...items); }
    prepend(...items) { this.children.unshift(...items); }
    replaceChildren(...items) { this.children=items; }
    setAttribute(k,v) { this.attributes[k]=v; }
    getAttribute(k) { return this.attributes[k]; }
    focus() {}
    querySelectorAll(s) { return this.children.flatMap(c=>c instanceof Element?[...(c.className?.split(' ').includes(s.slice(1))?[c]:[]),...c.querySelectorAll(s)]:[]); }
    addEventListener(k,v) { this.events[k]=v; }
    querySelector(s) { return this.children.find(c=>c.className===s.slice(1)) || new Element(); }
    getContext() { return {createRadialGradient:()=>({addColorStop(){}}),fillRect(){}}; }
    getBoundingClientRect() { return {left:0,top:0,width:this.clientWidth,height:this.clientHeight}; }
    setPointerCapture() {}
    closest() { return null; }
  }
  class Renderer {
    constructor() { this.domElement=new Element(); this.ratio=1; this.renders=0; }
    setPixelRatio(r) {this.ratio=r;}
    getPixelRatio() {return this.ratio;}
    setSize(w,h) {this.domElement.width=w*this.ratio;this.domElement.height=h*this.ratio;}
    render(scene,camera) {scene.updateMatrixWorld();camera.updateMatrixWorld();this.renders++;}
  }
  class Controls {
    constructor(camera) {this.camera=camera;this.target=new THREE.Vector3();this.enabled=true;}
    addEventListener() {}
    update() {this.camera.lookAt(this.target);this.camera.updateMatrixWorld();}
  }
  for (const [vlanCount,vmCount] of [[2,5],[3,20]]) {
    const elements=new Map(), $=s=>{if(!elements.has(s))elements.set(s,new Element());return elements.get(s);};
    $('#topo-edit-tools').hidden=true;
    const networks=Array.from({length:vlanCount},(_,i)=>({name:i?'vlan-'+i:'default',vlan:i*10+1,nodes:['node-a','node-b']}));
    const vms=Array.from({length:vmCount},(_,i)=>({uuid:'vm-'+i,name:['win-app','linux-db','worker'][i%3]+'-'+i,state:i%5===4?'stopped':'running',os_type:['windows','linux','other'][i%3],node:i%2?'node-a':'node-b',nics:i===0?[{network:networks[0].name,mac:'52:54:00:00:00:01'},{network:networks[1].name,mac:'52:54:00:00:00:02'}]:[{network:networks[i%vlanCount].name}],ips:['10.0.'+(i%vlanCount)+'.'+(i+10)]}));
    vms[0].name='db-production-service-123456789';vms[0].ips.push('10.0.11.160');
    const data={key:'test',networks,vms,stats:Object.fromEntries(vms.map(v=>[v.uuid,{net_rx_bps:150000,net_tx_bps:30000}])),groups:{members:{}},rules:[{src:'any',dst:'default',action:'deny',enabled:true}]};
    const doc={querySelector:$,createElement:()=>new Element(),createElementNS:()=>new Element(),createTextNode:text=>({textContent:text}),addEventListener(){},hidden:false};
    const liveVMs=structuredClone(vms);
    const window={NetworkCore:core,NetworkUI:{getData:()=>data,selectVM:id=>{window.selected=id;},
      stageNic:(uuid,index,network)=>{data.vms=core.stageNicMove(data.vms,uuid,index,network,data.networks);data.pending=[uuid];},
      openRule:(src,dst)=>{window.ruleDraft={src,dst};}
    }};
    const storage=new Map(),localStorage={getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)};
    let pending=0;
    const motion={matches:true,addEventListener(){}};
    const api=new Function('THREE','OrbitControls','window','document','matchMedia','ResizeObserver','MutationObserver','devicePixelRatio','localStorage','requestAnimationFrame','cancelAnimationFrame',source+'\nreturn {draw,layout,setView,finishDrag,selectVM,up,move,down, snapshot:()=>({drag,nodes,labels,beams,particles,renderer,camera,controls,scans,lamps,zones,fitPoints}),setDrag:d=>drag=d};')({...THREE,WebGLRenderer:Renderer},Controls,window,doc,()=>motion,class {observe(){}},class {observe(){}},2,localStorage,()=>++pending,()=>{pending=0;});
    assert.equal(api.snapshot().renderer,undefined,'Layers starts without a WebGL renderer');
    assert.equal(storage.get('nw-topology-view'),'layers');
    const layerBoard=$('#nw-three').children.find(c=>c.className==='nw-layer-board');
    assert(layerBoard&&!layerBoard.hidden,'Layers is the default view');
    assert.equal(layerBoard.children.length,3,'uplink, shared fabric and VLAN layers');
    const layerTools=$('#nw-three').children.find(c=>c.className==='nw-layer-tools');
    const layerSearch=layerTools.children[0];
    const layerVMs=()=>layerBoard.querySelectorAll('.nw-layer-vm');
    const layerZones=()=>layerBoard.querySelectorAll('.nw-layer-zone');
    assert.equal(layerVMs().length,vmCount+1,'primary and secondary connections render');
    const secondary=layerVMs().find(c=>c.className.includes('nw-layer-ghost'));
    assert(secondary.title.includes('NIC 2'));
    secondary.onclick();assert.equal(window.selected,vms[0].uuid);
    assert.equal(layerVMs().filter(c=>c.classes.has('selected')).length,2,'all selected connections highlight');
    layerTools.children[2].onclick();assert.equal(layerVMs().length,0,'Collapse all hides cards');
    assert(Object.values(JSON.parse(storage.get('test:hologram')).layerCollapsed).every(Boolean));
    layerSearch.value='10.0.11.160';layerSearch.oninput();
    assert.equal(layerVMs().length,2,'search uses every IP and opens matching zones');
    assert.equal(layerZones().length,2);
    assert(layerZones().every(z=>z.children[0].attributes['aria-expanded']==='true'));
    layerSearch.value='';layerSearch.oninput();assert.equal(layerVMs().length,0,'clearing search restores saved collapse');
    layerTools.children[1].onclick();
    $('#nw-stopped').checked=false;$('#nw-stopped').onchange();
    assert(layerVMs().every(c=>c.attributes['data-state']==='running'));
    $('#nw-stopped').checked=true;$('#nw-stopped').onchange();
    $('#nw-labels').checked=false;$('#nw-labels').onchange();
    assert.equal(layerBoard.querySelectorAll('.nw-layer-secondary').filter(c=>c.className==='nw-layer-secondary'&&c.textContent.startsWith('10.')).length,0);
    $('#nw-labels').checked=true;$('#nw-labels').onchange();
    assert(layerBoard.querySelectorAll('.nw-layer-traffic').length>0);
    $('#nw-traffic').checked=false;$('#nw-traffic').onchange();
    assert.equal(layerBoard.querySelectorAll('.nw-layer-traffic').length,0);
    $('#nw-traffic').checked=true;$('#nw-traffic').onchange();
    const originalVMs=data.vms;
    data.vms=Array.from({length:200},(_,i)=>({...vms[0],uuid:'large-'+i,name:'large-'+i,nics:[{network:'default'}]}));
    window.Network3D.update();assert.equal(layerVMs().length,12,'crowded zone initially bounds DOM to 12 cards');
    const more=layerBoard.querySelectorAll('.nw-layer-more')[0];assert.equal(more.textContent,'Show 188 more');more.onclick();
    assert.equal(layerVMs().length,200,'Show more reveals remaining VMs');
    data.vms=originalVMs;window.Network3D.update();
    api.setView('edit');window.Network3D.update();assert.equal(api.snapshot().renderer,undefined,'legacy editor update does not require WebGL');
    api.setView('invalid');assert.equal(storage.get('nw-topology-view'),'layers','invalid stored view falls back to Layers');
    api.setView('3d');
    assert.equal(storage.get('nw-topology-view'),'3d','chosen view persists');
    api.draw(1);
    let snapshot=api.snapshot();
    assert.equal(snapshot.nodes.filter(n=>!n.userData.ghost).length,vmCount);
    assert.equal(snapshot.nodes.filter(n=>n.userData.ghost).length,1,'secondary NIC has a ghost');
    assert.equal(snapshot.renderer.ratio,1.5);
    assert.equal(snapshot.controls.autoRotate,false);
    const primary=snapshot.labels.find(l=>l.uuid===vms[0].uuid&&l.kind==='vm');
    assert.equal(Array.from(primary.el.children[0].textContent).length,24);
    assert.equal(primary.el.children[1].textContent,vms[0].ips[0]);
    assert(primary.el.title.includes(vms[0].name)&&primary.el.title.includes(vms[0].ips[1]),'tooltip preserves full details');
    assert(snapshot.labels.some(l=>l.el.textContent==='Trunk switch'));
    assert(snapshot.labels.some(l=>l.el.textContent==='Internet'));
    const at=snapshot.nodes[0].position.clone().add(new THREE.Vector3(0,1.5,0)).project(snapshot.camera),event={button:0,clientX:(at.x+1)*1114/2,clientY:(1-at.y)*700/2,stopImmediatePropagation(){this.stopped=true;}};
    api.down(event);assert.equal(api.snapshot().drag,null,'view mode cannot start a VM drag');assert(event.stopped,'VM inspection cannot orbit the scene');
    api.move(event);assert.equal(snapshot.renderer.domElement.style.cursor,'');
    const guide=$('#nw-three').querySelector('.nw-edit-guide');assert(guide.hidden);
    assert.equal($('.nw-view-tools').children.filter(c=>c.className==='nw-tool-group').length,2);
    assert(snapshot.camera.isOrthographicCamera);
    const assertFit=()=>{
      const snap=api.snapshot(),w=$('#nw-three').clientWidth,h=$('#nw-three').clientHeight;
      const ps=snap.fitPoints.map(p=>p.clone().project(snap.camera));
      ps.forEach(v=>assert(Math.abs(v.x)<=.94&&Math.abs(v.y)<=.94,'all projected meshes fit'));
      const xs=ps.map(p=>(p.x+1)*w/2),ys=ps.map(p=>(1-p.y)*h/2);
      for(const l of snap.labels.filter(l=>!l.el.hidden)){const x=parseFloat(l.el.style.left),y=parseFloat(l.el.style.top);xs.push(x,x+parseFloat(l.el.style.width));ys.push(y,y+l.height);}
      const left=Math.min(...xs),right=Math.max(...xs),top=Math.min(...ys),bottom=Math.max(...ys);
      assert(Math.max((right-left)/w,(bottom-top)/h)>=.85,'scene uses at least 85% of the limiting dimension');
      assert(Math.max((right-left)/w,(bottom-top)/h)<=.90,'meshes and labels stay near the 88% fit target');
      assert(Math.abs((left+right)/2-w/2)<w*.03&&Math.abs((top+bottom)/2-h/2)<h*.03,'combined projection is centered');
    };
    assertFit();

    const vmLabels=snapshot.labels.filter(l=>l.kind==='vm');
    assert.equal(vmLabels.filter(l=>!l.el.hidden).length,vmCount,`${vlanCount} VLAN / ${vmCount} VM labels visible`);
    const assertAttached=()=>{
      const snap=api.snapshot(),w=$('#nw-three').clientWidth,h=$('#nw-three').clientHeight;
      snap.labels.filter(l=>l.zone&&!l.el.hidden).forEach(l=>{
        const z=l.zone,corners=[];
        for(const x of [z.x-z.w/2,z.x+z.w/2])for(const zz of [z.z-z.d/2,z.z+z.d/2])corners.push(new THREE.Vector3(x,.74,zz));
        corners.sort((a,b)=>a.distanceToSquared(snap.camera.position)-b.distanceToSquared(snap.camera.position));
        const projected=corners[0].project(snap.camera);
        assert(Math.abs(l.anchor.x-(projected.x+1)*w/2)<.01&&Math.abs(l.anchor.y-(1-projected.y)*h/2)<.01,'VLAN caption follows the nearest zone corner');
      });
      snap.labels.filter(l=>l.owner&&!l.el.hidden).forEach(l=>{
        const points=[];l.owner.updateWorldMatrix(true,true);
        l.owner.traverse(o=>{if(!o.isMesh)return;o.geometry.computeBoundingBox();const b=o.geometry.boundingBox;
          for(const x of [b.min.x,b.max.x])for(const y of [b.min.y,b.max.y])for(const z of [b.min.z,b.max.z])points.push(new THREE.Vector3(x,y,z).applyMatrix4(o.matrixWorld).project(snap.camera));
        });
        const xs=points.map(p=>(p.x+1)*w/2),ys=points.map(p=>(1-p.y)*h/2),anchorX=(Math.min(...xs)+Math.max(...xs))/2,anchorY=Math.max(...ys);
        const x=parseFloat(l.el.style.left),y=parseFloat(l.el.style.top),width=parseFloat(l.el.style.width);
        assert(Math.abs(x+width/2-anchorX)<.01,'caption centered under its own projected model');
        assert(y>=anchorY&&y-anchorY<=6&&y-anchorY<=12,'caption within 12px below its own model anchor');
      });
    };
    assertAttached();
    // Force overlap at different camera depths and verify captions never move to avoid it.
    const [first,second]=snapshot.nodes.filter(n=>!n.userData.ghost&&n.userData.vm.os_type==='linux'),secondOriginal=second.position.clone();
    const viewDirection=new THREE.Vector3();snapshot.camera.getWorldDirection(viewDirection);
    second.position.copy(first.position).addScaledVector(viewDirection,.05);
    api.draw(1.01);assertAttached();
    const crowded=api.snapshot().labels.filter(l=>l.owner===first||l.owner===second);
    assert(crowded.some(l=>Number(l.el.style.opacity)<=.25),'overlap dims at least one caption');
    assert.equal(crowded.find(l=>l.owner===second).el.style.opacity,'.25','farther device caption dims');
    const dimmed=crowded.find(l=>Number(l.el.style.opacity)<=.25);
    if(dimmed.kind==='vm')assert(dimmed.el.children[1].hidden,'dim caption hides IP');
    dimmed.el.onpointerenter();api.draw(1.02);
    assert.equal(dimmed.el.style.opacity,'1','hover restores caption');assert.equal(dimmed.el.style.zIndex,'10000');
    dimmed.el.onpointerleave();second.position.copy(secondOriginal);
    // Orbit and zoom without rebuilding the scene; every rendered frame reprojects labels.
    const oldCamera=snapshot.camera.position.clone();snapshot.camera.position.add(new THREE.Vector3(8,0,-8));snapshot.controls.update();snapshot.camera.zoom=1.3;snapshot.camera.updateProjectionMatrix();
    api.draw(1.03);assertAttached();
    snapshot.camera.position.copy(oldCamera);snapshot.camera.zoom=1;snapshot.camera.updateProjectionMatrix();snapshot.controls.update();api.draw(1.04);
    $('#nw-labels').checked=false;api.draw(1.05);
    assert(api.snapshot().labels.filter(l=>!l.uuid).every(l=>l.el.hidden),'label toggle hides infrastructure and zone captions');
    $('#nw-labels').checked=true;api.draw(1.06);
    snapshot.beams.forEach(b=>b.curve.getPoints(32).forEach(p=>assert([p.x,p.y,p.z].every(Number.isFinite))));
    assert(snapshot.particles.length>0);
    const beforeIdle=pending;api.draw(1.1);assert.equal(pending,beforeIdle,'reduced motion does not enqueue a continuous render loop');
    const rendersBeforeTop=snapshot.renderer.renders;
    api.setView('top');api.draw(2);
    assert.equal(api.snapshot().renderer.renders,rendersBeforeTop,'HTML top view never renders WebGL');
    const top=$('#nw-three').children.find(c=>c.className==='nw-top-board');
    assert(top&&!top.hidden,'top view uses a separate HTML board');
    assert.equal(top.children[3].children.length,vlanCount);
    const cards=top.children[3].children.flatMap(z=>z.children[1].children);
    assert.equal(cards.filter(c=>!c.className.includes('nw-top-ghost')).length,vmCount);
    assert.equal(cards.filter(c=>c.className.includes('nw-top-ghost')).length,1);
    assert(cards.every(c=>!c.draggable),'view mode cannot drag cards');
    cards[0].onclick();assert.equal(window.selected,cards[0].attributes['data-vm']);
    data.editing=true;window.Network3D.update();
    const topZones=()=>top.children[3].children;
    const topCards=()=>topZones().flatMap(z=>z.children[1].children).filter(c=>c.attributes['data-vm']);
    const multiCard=topCards().find(c=>c.attributes['data-vm']===vms[0].uuid&&!c.className.includes('nw-top-ghost'));
    const transfer={setData(){}};multiCard.ondragstart({dataTransfer:transfer});
    topZones()[1].ondrop({preventDefault(){}});multiCard.ondragend();
    const topChoice=$('#nw-vm-panel').children.find(c=>c.className==='nw-nic-choice');
    assert(topChoice,'multi-NIC chooser survives dragend');
    const beforeTopMove=structuredClone(data.vms[0].nics);topChoice.children[1].onclick();
    assert.equal(data.vms[0].nics[0].network,networks[1].name);assert.deepEqual(data.vms[0].nics[1],beforeTopMove[1]);
    data.vms=structuredClone(liveVMs);data.pending=[];data.editing=false;
    api.setView('3d');api.draw(3);assert.equal(snapshot.controls.enableRotate,true);assertFit();
    $('#nw-three').clientWidth=760;$('#nw-three').clientHeight=560;api.draw(3.1);assertFit();
    $('#nw-three').clientWidth=1114;$('#nw-three').clientHeight=700;api.draw(3.2);assertFit();
    $('#nw-stopped').checked=false;$('#nw-stopped').onchange();api.draw(4);snapshot=api.snapshot();assert.equal(snapshot.nodes.filter(n=>!n.userData.ghost).length,vms.filter(v=>v.state==='running').length);
    const cameraBefore=api.snapshot().camera.position.clone(),targetBefore=api.snapshot().controls.target.clone();
    motion.matches=false;const fixedNodes=api.snapshot().nodes.map(n=>n.position.clone()),fixedLamps=api.snapshot().lamps.map(n=>n.visible);
    api.draw(1000);api.draw(2000);
    assert(api.snapshot().camera.position.equals(cameraBefore));assert(api.snapshot().controls.target.equals(targetBefore));
    api.snapshot().nodes.forEach((n,i)=>assert(n.position.equals(fixedNodes[i])));assert.deepEqual(api.snapshot().lamps.map(n=>n.visible),fixedLamps);
    data.stats={};window.Network3D.update();api.draw(5);assert(api.snapshot().camera.position.equals(cameraBefore),'stats refresh preserves the view');assert.equal(api.snapshot().particles.length,0,'unknown traffic stays still');
    api.selectVM(vms[0].uuid);assert.equal(window.selected,vms[0].uuid);
    const node=api.snapshot().nodes[0],original=node.position.clone();node.position.x+=.5;api.setDrag({node,moved:true,original});api.finishDrag();
    assert.equal(JSON.parse(storage.get('test:hologram')).positions[node.userData.locationKey].x,node.position.x-node.userData.origin.x);
    // Exercise production drop handlers. A single-NIC move stages only that NIC;
    // no API is used, and the unchanged inventory remains the conflict baseline.
    data.editing=true;window.Network3D.update();api.draw(6);
    snapshot=api.snapshot();assert.equal(guide.hidden,false,'edit instructions appear only in edit mode');
    guide.children[1].onclick();assert(guide.hidden,'edit instructions can be dismissed');
    assert.equal(snapshot.labels.filter(l=>l.kind==='shield').length,1,'one firewall shield');
    assert(snapshot.nodes.every(n=>n.position.y===.76),'all VMs stand on one floor');
    const movedNode=snapshot.nodes.find(n=>n.userData.vm.nics.length===1),oldVM=structuredClone(movedNode.userData.vm);
    const other=snapshot.zones.findIndex((z,i)=>networks[i].name!==movedNode.userData.net),zone=snapshot.zones[other];
    const start=movedNode.position.clone();movedNode.position.set(zone.x,.76,zone.z);
    api.setDrag({node:movedNode,moved:true,original:start});api.up({});api.draw(7);
    assert.equal(data.vms.find(v=>v.uuid===oldVM.uuid).nics[0].network,networks[other].name);
    assert.equal(liveVMs.find(v=>v.uuid===oldVM.uuid).nics[0].network,oldVM.nics[0].network,'live state untouched');
    assert(api.snapshot().labels.find(l=>l.uuid===oldVM.uuid).el.classes.has('pending'));
    assert(api.snapshot().beams.some(b=>b.line?.material.isLineDashedMaterial),'staged cables dashed');
    // Shift-drag to a VM opens the shared rule popup with the exact endpoints.
    snapshot=api.snapshot();const sourceNode=snapshot.nodes[0],targetNode=snapshot.nodes.find(n=>n.userData.vm.uuid!==sourceNode.userData.vm.uuid);
    const world=targetNode.position.clone().add(new THREE.Vector3(0,1.5,0)),screen=world.project(snapshot.camera);
    api.setDrag({node:sourceNode,moved:true,rule:true,original:sourceNode.position.clone()});
    api.up({clientX:(screen.x+1)*1114/2,clientY:(1-screen.y)*700/2});
    assert.deepEqual(window.ruleDraft,{src:'vm:'+sourceNode.userData.vm.name,dst:'vm:'+targetNode.userData.vm.name});
    // A multi-NIC drop must ask which adapter before mutating the draft.
    snapshot=api.snapshot();const multiNode=snapshot.nodes.find(n=>n.userData.vm.nics.length===2),multiBefore=structuredClone(multiNode.userData.vm.nics);
    const otherZone=snapshot.zones.findIndex((z,i)=>networks[i].name!==multiNode.userData.net),drop=snapshot.zones[otherZone];
    const multiStart=multiNode.position.clone();multiNode.position.set(drop.x,.76,drop.z);
    api.setDrag({node:multiNode,moved:true,original:multiStart});api.up({});
    assert.deepEqual(data.vms.find(v=>v.uuid===multiNode.userData.vm.uuid).nics,multiBefore);
    const choice=$('#nw-vm-panel').children.find(c=>c.className==='nw-nic-choice');assert(choice,'NIC chooser remains visible after drop');
    choice.children[1].onclick();
    const afterMulti=data.vms.find(v=>v.uuid===multiNode.userData.vm.uuid).nics;
    assert.equal(afterMulti[0].network,networks[otherZone].name);assert.equal(afterMulti[0].mac,multiBefore[0].mac);assert.deepEqual(afterMulti[1],multiBefore[1]);
    // Cancelling a gesture never changes the staged adapter or stored position.
    const cancelled=api.snapshot().nodes[0],before=cancelled.position.clone(),draftBefore=JSON.stringify(data.vms);
    cancelled.position.x+=10;api.setDrag({node:cancelled,moved:true,original:before});api.finishDrag(false);
    assert(cancelled.position.equals(before));assert.equal(JSON.stringify(data.vms),draftBefore);
    data.networks.push({name:'empty',vlan:99});window.Network3D.update();api.draw(8);
    const emptyLabel=api.snapshot().labels.find(l=>l.kind==='empty'&&l.el.textContent==='No VMs');assert(emptyLabel);assert.equal(emptyLabel.el.textContent,'No VMs');assert.equal(emptyLabel.el.hidden,false);
    const emptyZone=api.snapshot().zones.at(-1);assert.equal(emptyLabel.position.x,emptyZone.x);assert.equal(emptyLabel.position.z,emptyZone.z);
    doc.hidden=true;const renders=api.snapshot().renderer.renders;api.draw(6);assert.equal(api.snapshot().renderer.renders,renders);
  }
  for(const vlanCount of [0,1,2,3,4,7]) {
    const networks=Array.from({length:vlanCount},(_,i)=>({name:'net-'+i}));
    const vms=Array.from({length:20},(_,i)=>({uuid:String(i),state:'running',nics:[{network:'net-'+(i%Math.max(1,vlanCount))}]}));
    const layers=core.dioramaLayout(networks,vms);
    assert.equal(layers.length,vlanCount);
    layers.forEach(l=>l.slots.forEach(p=>assert.deepEqual(core.clampSlot(p,l),{x:p.x,z:p.z})));
    assert(layers.every(l=>l.y===0),'all VLAN counts use a single floor');
    layers.forEach((l,i)=>layers.slice(i+1).forEach(q=>assert(Math.abs(l.x-q.x)>=(l.w+q.w)/2 || Math.abs(l.z-q.z)>=(l.d+q.d)/2,'zones do not overlap')));
    const slots=layers.flatMap(l=>l.slots.map(p=>({x:l.x+p.x,z:l.z+p.z})));
    slots.forEach((p,i)=>slots.slice(i+1).forEach(q=>assert(Math.hypot(p.x-q.x,p.z-q.z)>=5.3,'enlarged VMs do not overlap')));
  }
  const multi=[{uuid:'multi',name:'multi',state:'running',nics:[{network:'a',mac:'first'},{network:'b',mac:'second'}]}],nets=[{name:'a'},{name:'b'}];
  const multiSlots=core.dioramaLayout(nets,multi).flatMap(z=>z.slots);
  assert.equal(multiSlots.filter(s=>!s.ghost).length,1,'one primary model');assert.equal(multiSlots.filter(s=>s.ghost).length,1,'one secondary ghost');
  const duplicate=[{...multi[0],nics:[...multi[0].nics,{network:'b'}]}];assert.equal(core.dioramaLayout(nets,duplicate)[1].slots.length,1,'duplicate NICs in a VLAN share one ghost');
  const staged=core.stageNicMove(multi,'multi',1,'a',nets);
  assert.deepEqual(staged[0].nics,[{network:'a',mac:'first'},{network:'a',mac:'second'}]);
  assert.equal(multi[0].nics[1].network,'b');
  assert.throws(()=>core.stageNicMove(multi,'multi',2,'a',nets));
  assert.throws(()=>core.stageNicMove(multi,'multi',0,'missing',nets));
  assert.deepEqual(core.draftRuleFromDrag(multi[0],'b'),{src:'vm:multi',dst:'b'});
  assert.deepEqual(core.draftRuleFromDrag(multi[0],'any'),{src:'vm:multi',dst:'any'});
  assert.equal(core.draftRuleFromDrag(multi[0],'vm:multi'),null);
  console.log('Production diorama: 2 VLAN / 5 VM and 3 VLAN / 20 VM single-floor geometry, labels, staged single/multi-NIC drops, policy drag, views, traffic, persistence and idle checks passed');
}
checkDiorama().catch(e=>{console.error(e);process.exitCode=1;});

// Run the production adapter with local transaction mocks: Save must use the
// existing 2D editor, and policy gestures must open the existing draft dialog.
async function checkSharedEditor() {
  const fs=require('node:fs'),source=fs.readFileSync(require.resolve('../../ibhics/manager/static/app.js'),'utf8');
  const adapter=source.slice(source.indexOf('window.NetworkUI={'),source.indexOf('// Terminal (v0.8)'));
  const live={networks:[{name:'a'},{name:'b'}],vms:[{uuid:'one',name:'one',nics:[{network:'a',mac:'identity'}]}],guests:{},stats:{},groups:{members:{}}};
  const ntopo={edit:null},nw={draft:null},calls=[];
  let allowed=true;
  const window={Network3D:{update:()=>calls.push('update')}};
  const elements={'#nw-apply':{click:()=>calls.push('safe apply button')}};
  const topoStartEdit=()=>{if(allowed)ntopo.edit={base:structuredClone(live),vms:structuredClone(live.vms),networks:structuredClone(live.networks)};};
  const topoSaveEdit=async()=>{calls.push('2D Save');live.vms=structuredClone(ntopo.edit.vms);ntopo.edit=null;};
  const topoPlan=(_base,draft)=>draft.vms.filter((v,i)=>JSON.stringify(v.nics)!==JSON.stringify(live.vms[i].nics)).map(v=>({type:'patch',uuid:v.uuid}));
  new Function('window','state','ntopo','nw','NetworkCore','topoData','nwRules','topoLayoutKey','canOperate','topoPlan','topoStartEdit','topoSaveEdit','topoEndEdit','drawTopology','nwOpenRule','$',adapter)(
    window,live,ntopo,nw,core,()=>ntopo.edit||live,()=>[],()=> 'test',()=>allowed,topoPlan,topoStartEdit,topoSaveEdit,()=>{ntopo.edit=null;},()=>calls.push('draw'),(src,dst)=>{nw.draft={src,dst};},s=>elements[s]);
  const ui=window.NetworkUI;
  ui.beginEdit();ui.stageNic('one',0,'b');
  assert.equal(live.vms[0].nics[0].network,'a');
  assert.equal(ui.getData().vms[0].nics[0].network,'b');assert.deepEqual(ui.getData().pending,['one']);
  ui.discardEdit();assert.equal(ui.getData().vms[0].nics[0].network,'a');
  ui.beginEdit();ui.stageNic('one',0,'b');await ui.saveEdit();
  assert.equal(live.vms[0].nics[0].network,'b');assert(calls.includes('2D Save'));
  ui.openRule('vm:one','any');assert.deepEqual(nw.draft,{src:'vm:one',dst:'any'});
  ui.applyRules();assert(calls.includes('safe apply button'));
  ui.beginEdit();allowed=false;ui.stageNic('one',0,'a');assert.equal(ui.getData().vms[0].nics[0].network,'b','viewers cannot stage');
  allowed=true;ntopo.edit.saving=true;ui.stageNic('one',0,'a');ui.discardEdit();assert(ntopo.edit,'saving draft cannot be discarded');
  assert.equal(ui.getData().vms[0].nics[0].network,'b');
  console.log('Shared 2D NIC draft: staging, discard, Save delegation, permissions and policy safe-apply routing passed');
}
checkSharedEditor().catch(e=>{console.error(e);process.exitCode=1;});
