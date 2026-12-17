/* Networks around one globe. All dependencies are vendored; no network services. */
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import * as kit from './scene-kit.js';
const $ = s => document.querySelector(s), core = window.NetworkCore;
const host = $('#nw-three'), motion = matchMedia('(prefers-reduced-motion: reduce)');
let composer=null, bloom=null, tickers=[], themed='', slow=0, lastDraw=0;
const focusBase=new WeakMap();
let pathFocus=null, physicalGroups=[];
let drawn='';
let selectedVM=null, editMode=false, zones=[], zoneNetworks=[], rulePreview=null;
let focusedZone=null, zoneGroups=[], hoveredObject=null, lamps=[], scans=[], equipment=[], fitAspect=0, fitPoints=[], editHintDismissed=false;
const bounds=new THREE.Box3(), unitBox=new THREE.BoxGeometry(1,1,1), unitSphere=new THREE.SphereGeometry(1,12,8), edgeCache=new Map(), materialCache=new Set(), fills=new Map();
const glowCanvas=document.createElement('canvas');glowCanvas.width=glowCanvas.height=64;
const ctx=glowCanvas.getContext('2d'), gradient=ctx.createRadialGradient(32,32,0,32,32,32);
gradient.addColorStop(0,'#ffffffbb');gradient.addColorStop(.25,'#ffffff33');gradient.addColorStop(1,'#ffffff00');ctx.fillStyle=gradient;ctx.fillRect(0,0,64,64);
const glowTexture=new THREE.CanvasTexture(glowCanvas);
let renderer, scene, camera, controls, frame = 0, nodes = [], labels = [], beams = [], particles = [], key = '', prefs = {}, mode = '3d', drag = null, hover = null;
const ray = new THREE.Raycaster(), pointer = new THREE.Vector2(), plane = new THREE.Plane(), intersection = new THREE.Vector3();
const overlay = document.createElement('div'); overlay.className = 'nw-labels';
host.append(overlay);
const leaders=document.createElementNS('http://www.w3.org/2000/svg','svg');leaders.classList.add('nw-leaders');leaders.setAttribute('aria-hidden','true');host.append(leaders);
const themeColors=new WeakMap();
// The top view has its own DOM layout and never renders a Three.js scene.
const topBoard=document.createElement('div');topBoard.className='nw-top-board';topBoard.hidden=true;host.append(topBoard);
let topDrag=null,topFrame=0,topRefs=null;
new ResizeObserver(()=>scheduleTopLines()).observe(topBoard);
function topText(tag,text,className=''){
  const el=document.createElement(tag);el.className=className;el.textContent=text;return el;
}
function topDevice(kind,name,secondary=''){
  const card=document.createElement('div');card.className='nw-top-card nw-top-equipment';
  const icon=document.createElement('span');icon.innerHTML=core.deviceIcon(kind);const copy=document.createElement('div');
  const title=topText('strong',name);title.title=name;copy.append(title,topText('small',secondary,'nw-top-secondary'));card.append(icon,copy);return card;
}
function renderTop(data){
  syncEditToolbar();topBoard.hidden=false;host.setAttribute('data-view','top');
  topBoard.classList.toggle('nw-top-no-labels',!$('#nw-labels').checked);
  const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');svg.classList.add('nw-top-lines');svg.setAttribute('aria-hidden','true');
  const infra=document.createElement('div');infra.className='nw-top-infra';
  const internet=topDevice('internet','Internet / external router'),uplink=topDevice('switch','Trunk switch (uplink)'),firewall=topDevice('firewall','Firewall · '+data.rules.length+' rules');infra.append(internet,uplink,firewall);
  const racks=document.createElement('div');racks.className='nw-top-racks';
  const names=new Set([...(data.nodes||[]).map(n=>n.name),...data.networks.flatMap(n=>n.nodes||[n.node].filter(Boolean)),...data.vms.map(v=>v.node).filter(Boolean)]);
  for(const name of names){const node=data.nodes?.find(n=>n.name===name),status=node?(node.online?'Online':'Offline'):'Status unknown',card=topDevice('node','ibHiCS node: '+name,status);card.setAttribute('data-state',node?.online?'running':'unknown');racks.append(card);}
  const grid=document.createElement('div');grid.className='nw-top-zones';
  const zoneRefs=[],cards=new Map();
  core.topViewLayout(data.networks,data.vms,$('#nw-stopped').checked).forEach(({network,cards:members},i)=>{
    const color=prefs.colors?.[network.name]||palette[i%palette.length],zone=document.createElement('section');zone.className='nw-top-zone';zone.style.setProperty('--zone-color',color);
    const heading=document.createElement('header'),name=topText('strong',network.name+' · VLAN '+(network.vlan||1)),count=topText('small',members.length+' VM'+(members.length===1?'':'s'));name.title=name.textContent;heading.append(name,count);
    const body=document.createElement('div');body.className='nw-top-vms';
    for(const {vm,ghost} of members){
      const card=document.createElement('button');card.type='button';card.className='nw-top-card nw-top-vm'+(ghost?' nw-top-ghost':'');card.classList.toggle('pending',!!data.pending?.includes(vm.uuid));card.classList.toggle('selected',vm.uuid===selectedVM);card.setAttribute('data-state',vm.state);
      card.title=[vm.name,ghost?'Also connected to '+network.name:'',...(vm.ips||[]),...vm.nics.map(n=>n.network)].filter(Boolean).join(' · ');
      card.setAttribute('aria-label',card.title);card.setAttribute('data-vm',vm.uuid);
      const icon=document.createElement('span');icon.innerHTML=core.deviceIcon(core.detectOS(vm),{stopped:vm.state!=='running'});
      const copy=document.createElement('div');copy.append(topText('strong',vm.name));if(!ghost)copy.append(topText('small',vm.ips?.[0]||'No IP','nw-top-secondary'));
      const dot=topText('span','●','nw-top-status');dot.title=vm.state;card.append(icon,copy,dot);
      card.onclick=()=>{selectVM(vm.uuid);for(const ref of topRefs.cards.values())ref.el.classList.toggle('selected',ref.vm.uuid===vm.uuid);};
      card.draggable=editMode&&!data.saving&&data.canEdit!==false;
      card.ondragstart=e=>{if(!card.draggable){e.preventDefault();return;}topDrag={vm,network:network.name};e.dataTransfer.effectAllowed='move';e.dataTransfer.setData('text/plain',vm.uuid);};
      card.ondragend=()=>{if(topDrag){topDrag=null;update();}};
      body.append(card);if(!ghost)cards.set(vm.uuid,{el:card,vm});
    }
    if(!members.length)body.append(topText('p','No VMs','nw-top-empty'));
    zone.ondragover=e=>{if(topDrag&&editMode&&!window.NetworkUI.getData().saving){e.preventDefault();e.dataTransfer.dropEffect='move';zone.classList.add('nw-top-drop');}};
    zone.ondragleave=()=>zone.classList.remove('nw-top-drop');
    zone.ondrop=e=>{e.preventDefault();zone.classList.remove('nw-top-drop');const source=topDrag;topDrag=null;const fresh=window.NetworkUI.getData();if(!source||!fresh.editing||fresh.saving||fresh.canEdit===false)return;const vm=fresh.vms.find(v=>v.uuid===source.vm.uuid);if(vm&&source.network!==network.name)chooseNic(vm,network.name);};
    zone.append(heading,body);grid.append(zone);zoneRefs.push({heading,color,members});
  });
  if(!data.networks.length)grid.append(topText('p','No VLAN zones','nw-top-empty'));
  topBoard.replaceChildren(svg,infra,racks,grid);topRefs={svg,uplink,internet,firewall,zones:zoneRefs,cards,data};
  if(selectedVM&&data.vms.some(v=>v.uuid===selectedVM))selectVM(selectedVM);colors();scheduleTopLines();
}
function scheduleTopLines(){if(mode==='top'&&!topFrame)topFrame=requestAnimationFrame(()=>{topFrame=0;drawTopLines();});}
function drawTopLines(){
  if(mode!=='top'||!topRefs||topBoard.hidden)return;
  const {svg,uplink,internet,firewall,zones,cards,data}=topRefs,base=topBoard.getBoundingClientRect();
  if(!base.width)return;
  svg.replaceChildren();svg.setAttribute('viewBox',`0 0 ${base.width} ${base.height}`);
  const anchor=(el,edge='center')=>{const r=el.getBoundingClientRect();return {x:r.left-base.left+r.width/2,y:r.top-base.top+(edge==='bottom'?r.height:edge==='top'?0:r.height/2)};};
  const path=(d,color,kind)=>{const p=document.createElementNS(svg.namespaceURI,'path');p.setAttribute('d',d);p.setAttribute('stroke',color);p.setAttribute('class',kind);svg.append(p);};
  const curve=(a,b)=>`M ${a.x} ${a.y} C ${a.x} ${(a.y+b.y)/2}, ${b.x} ${(a.y+b.y)/2}, ${b.x} ${b.y}`;
  for(const target of [internet,firewall])path(curve(anchor(uplink),anchor(target)),'#97d6f8','nw-top-link');
  for(const zone of zones){const d=curve(anchor(uplink,'bottom'),anchor(zone.heading,'top'));path(d,zone.color,'nw-top-link');
    const traffic=zone.members.some(({vm})=>vm.state==='running'&&((data.stats?.[vm.uuid]?.net_rx_bps||0)+(data.stats?.[vm.uuid]?.net_tx_bps||0)>0));
    if(traffic&&$('#nw-traffic').checked&&!motion.matches)path(d,zone.color,'nw-top-flow');
  }
  if(!$('#nw-lines').checked)return;
  const endpoints=end=>[...cards.values()].filter(({vm})=>core.matches(end,{vm,ips:vm.ips||[],networks:vm.nics.map(n=>n.network)},data.groups?.members||{}));
  for(const rule of data.rules){if(rule.enabled===false)continue;for(const a of endpoints(rule.src))for(const b of endpoints(rule.dst)){
    if(a===b)continue;const from=anchor(a.el),to=anchor(b.el),bend=Math.max(35,Math.abs(from.x-to.x)*.25);
    path(`M ${from.x} ${from.y} C ${from.x+bend} ${from.y-35}, ${to.x+bend} ${to.y-35}, ${to.x} ${to.y}`,rule.action==='allow'?'#81f2bd':'#f47680','nw-top-rule');
  }}
}

const palette = ['#97d6f8','#b3a5dc','#d0dbea','#83f2c5','#a49bcc'];
function readPrefs(k) {try{const value=JSON.parse(localStorage.getItem(k+':hologram-v2') || 'null'),old=JSON.parse(localStorage.getItem(k+':hologram') || '{}');return value&&typeof value==='object'&&!Array.isArray(value)?value:{colors:old?.colors||{}};}catch{return {};}}
function savePrefs() {try{localStorage.setItem(key+':hologram-v2',JSON.stringify(prefs));}catch{/* Storage may be disabled. Arrangement still works for this session. */}}
function active() {return mode==='3d' && !!renderer && !document.hidden && $('#page-network').classList.contains('active') && $('#tab-net-topology').classList.contains('active') && !$('#nw-three-wrap').hidden;}
function ensure() {
  ensureChrome();
  if(renderer)return true;
  try {
    renderer=new THREE.WebGLRenderer({antialias:true,alpha:true});renderer.setPixelRatio(Math.min(devicePixelRatio,1.5));renderer.setClearColor?.(0,0);renderer.toneMapping=THREE.ACESFilmicToneMapping;if(renderer.shadowMap){renderer.shadowMap.enabled=true;renderer.shadowMap.type=THREE.PCFSoftShadowMap;}host.prepend(renderer.domElement);
    scene=new THREE.Scene();camera=new THREE.PerspectiveCamera(30,1,1,1000);
    // Glow is an extra: without it the scene still renders directly.
    try{kit.studio(renderer,scene);({composer,bloom}=kit.createComposer(renderer,scene,camera));}catch(error){composer=bloom=null;console.warn('Network glow unavailable',error);}
    controls=new OrbitControls(camera,renderer.domElement);controls.enableDamping=false;controls.autoRotate=false;controls.maxPolarAngle=1.2;
    controls.addEventListener('change',wake);
    renderer.domElement.addEventListener('pointerdown',down,true);
    renderer.domElement.addEventListener('pointermove',move);
    renderer.domElement.addEventListener('pointerleave',()=>{hover=null;hoveredObject=null;wake();});
    renderer.domElement.addEventListener('pointerup',up);
    renderer.domElement.addEventListener('pointercancel',()=>{finishDrag(false);update();wake();});
    renderer.domElement.addEventListener('lostpointercapture',()=>{if(drag){finishDrag(false);update();wake();}});
    new ResizeObserver(()=>{fit();wake();}).observe(host);
    return true;
  }catch(e){host.querySelector('.nw-scene-hint').textContent='3D unavailable. Use the 2D NIC editor to view and manage connections.';return false;}
}
let chromeReady=false;
function ensureChrome(){
  if(chromeReady)return;
  chromeReady=true;
    const button=document.createElement('button');button.className='nw-panel-toggle';button.textContent='Hide details';button.setAttribute('aria-expanded','true');
    button.onclick=()=>{const closed=$('#nw-three-wrap').classList.toggle('nw-panel-closed');button.textContent=closed?'Show details':'Hide details';button.setAttribute('aria-expanded',String(!closed));};host.append(button);editToolbar();
}
// Kit models theme themselves and own their materials.
function studioModel(parent,object,scale=1){object.scale.setScalar(scale);object.traverse(o=>{o.userData.kit=true;});parent.add(object);return object;}
function fill(color,opacity){const id=color+':'+opacity;if(!fills.has(id)){const m=new THREE.MeshBasicMaterial({color,transparent:opacity<1,opacity,depthWrite:opacity>=1});fills.set(id,m);materialCache.add(m);}return fills.get(id);}
function modelPart(parent,geometry,color,x,y,z,sx=1,sy=1,sz=1,opacity=.38){
  const mesh=new THREE.Mesh(geometry,fill(color,opacity));mesh.position.set(x,y,z);mesh.scale.set(sx,sy,sz);parent.add(mesh);
  if(opacity<.8){if(!edgeCache.has(geometry.uuid)&&[unitBox,unitSphere].includes(geometry))edgeCache.set(geometry.uuid,new THREE.EdgesGeometry(geometry));const edges=edgeCache.get(geometry.uuid)||new THREE.EdgesGeometry(geometry);mesh.add(new THREE.LineSegments(edges,new THREE.LineBasicMaterial({color,transparent:true,opacity:.85})));}return mesh;
}
function box(parent,color,x,y,z,w,h,d,opacity=.38){return modelPart(parent,unitBox,color,x,y,z,w,h,d,opacity);}
function halo(parent,color,x,y,z,size){const s=new THREE.Sprite(new THREE.SpriteMaterial({map:glowTexture,color,transparent:true,opacity:.4,blending:THREE.AdditiveBlending,depthWrite:false}));s.position.set(x,y,z);s.scale.setScalar(size);parent.add(s);}
function roundedPlate(w,d){
  const s=new THREE.Shape(),r=.65,x=-w/2,z=-d/2;s.moveTo(x+r,z);s.lineTo(x+w-r,z);s.quadraticCurveTo(x+w,z,x+w,z+r);s.lineTo(x+w,z+d-r);s.quadraticCurveTo(x+w,z+d,x+w-r,z+d);s.lineTo(x+r,z+d);s.quadraticCurveTo(x,z+d,x,z+d-r);s.lineTo(x,z+r);s.quadraticCurveTo(x,z,x+r,z);
  const g=new THREE.ExtrudeGeometry(s,{depth:.58,bevelEnabled:true,bevelSegments:2,steps:1,bevelSize:.1,bevelThickness:.1,curveSegments:6});g.rotateX(-Math.PI/2);return g;
}
function route(a,b){
  const bend=Math.min(5,a.distanceTo(b)*.12);
  return new THREE.CubicBezierCurve3(a.clone(),a.clone().lerp(b,.3).add(new THREE.Vector3(0,bend,0)),a.clone().lerp(b,.72).add(new THREE.Vector3(0,bend,0)),b.clone());
}
function stream(curve,color,active,radius=.13){const mesh=kit.energyTube((curve.corners||curve.getPoints(16)).map(p=>p.toArray()),{color,radius,active});mesh.userData.kit=true;mesh.userData.flows=active;
  if(curve.corners){const rail=new THREE.Mesh(new THREE.TubeGeometry(new THREE.LineCurve3(curve.corners[0],curve.corners.at(-1)),1,radius*.8,8),kit.neon(color));rail.material.emissiveIntensity=.75;rail.material.transparent=true;rail.material.opacity=.8;rail.userData.kit=true;mesh.add(rail);}
  scene.add(mesh);return mesh;}
function tube(curve,color,opacity=.65,radius=.055){const mesh=new THREE.Mesh(new THREE.TubeGeometry(curve,48,radius,6,false),fill(color,opacity));scene.add(mesh);return mesh;}
// Right-angled cable with small rounded corners.
function elbow(points){const out=[points[0]];for(let i=1;i<points.length-1;i++){const p=points[i],before=p.clone().sub(points[i-1]),after=points[i+1].clone().sub(p),r=Math.min(.9,before.length()/2.2,after.length()/2.2);if(r<.01)continue;out.push(p.clone().addScaledVector(before.normalize(),-r),p.clone().addScaledVector(before,-r*.3).addScaledVector(after.normalize(),r*.3),p.clone().addScaledVector(after,r));}out.push(points.at(-1));const path=new THREE.CurvePath();for(let i=1;i<out.length;i++)if(out[i].distanceTo(out[i-1])>1e-4)path.add(new THREE.LineCurve3(out[i-1],out[i]));path.corners=out;return path;}
const vmSpeed=vm=>{const s=window.NetworkUI.getData().stats?.[vm.uuid];return (s?.net_rx_bps||0)+(s?.net_tx_bps||0);};
const traffic=()=>window.NetworkUI.getData().vms.some(v=>v.state==='running'&&vmSpeed(v)>0);
function cable(a,b,color,vm=null,pending=false,corners=null){const curve=corners?elbow([a,...corners.map(c=>new THREE.Vector3(...c)),b]):route(a,b);let line;if(pending){const g=new THREE.BufferGeometry().setFromPoints(curve.getPoints(80));line=new THREE.Line(g,new THREE.LineDashedMaterial({color,dashSize:.3,gapSize:.22}));line.computeLineDistances();scene.add(line);}else line=stream(curve,color,vm?vm.state==='running'&&vmSpeed(vm)>0:traffic(),vm?.1:.17);beams.push({curve,line,a,b,vm});const stats=vm&&window.NetworkUI.getData().stats[vm.uuid],speed=(stats?.net_rx_bps||0)+(stats?.net_tx_bps||0);
  if(vm?.state==='running'&&speed>0){const intensity=Math.min(1,Math.log10(1+speed)/8);for(let i=0;i<1+Math.floor(intensity*4);i++){const dot=new THREE.Mesh(unitSphere,fill('#e2f8ff',1));dot.scale.setScalar(.08);scene.add(dot);particles.push({mesh:dot,curve,offset:i/5,speed:.08+intensity*.25});}}
}
function rack(parent,color,x,z,online=null){equipment.push(box(parent,color,x,1.9,z,1.45,2.65,1.2,.45));box(parent,'#1d2836',x,1.9,z+.62,1.23,2.38,.06,.9);for(let i=0;i<6;i++){box(parent,color,x,.92+i*.37,z+.69,1.08,.23,.1);lamps.push(box(parent,online===true?'#81f2cb':'#87929f',x+.39,.92+i*.37,z+.76,.09,.055,.04,1));}deviceDecal(parent,'node',x,1.9,z+.8,1.15);halo(parent,color,x,1.6,z,4);}
function switchModel(parent,color,x,z){equipment.push(box(parent,color,x,.87,z,2.5,.42,1.05,.5));for(let i=0;i<8;i++)lamps.push(box(parent,'#81f2cb',x-.95+i*.27,.87,z+.55,.14,.13,.05,1));deviceDecal(parent,'switch',x,.9,z+.59,.65);for(const dx of [-1,1])box(parent,color,x+dx,1.35,z-.36,.06,.8,.06,.8);}
// Decode our shared SVG once per kind/state into a retained CanvasTexture.
// Textures survive scene refreshes; per-model materials are disposed by update().
const deviceTextures=new Map();
function deviceTexture(kind,stopped=false,symbolOnly=false){
  const key=kind+':'+stopped+':'+symbolOnly;
  if(deviceTextures.has(key))return deviceTextures.get(key);
  const canvas=document.createElement('canvas');canvas.width=canvas.height=256;
  const texture=new THREE.CanvasTexture(canvas);texture.colorSpace=THREE.SRGBColorSpace;deviceTextures.set(key,texture);
  const image=document.createElement('img');
  image.onload=()=>{const context=canvas.getContext('2d');context.clearRect(0,0,256,256);context.drawImage(image,0,0,256,256);texture.needsUpdate=true;wake();};
  image.src='data:image/svg+xml;charset=utf-8,'+encodeURIComponent(core.deviceIcon(kind,{stopped,symbolOnly}));
  return texture;
}
function deviceDecal(parent,kind,x,y,z,size,stopped=false,symbolOnly=false){
  const material=new THREE.MeshBasicMaterial({map:deviceTexture(kind,stopped,symbolOnly),transparent:true,opacity:stopped ? .5 : 1,depthWrite:false,side:THREE.DoubleSide});
  const mesh=new THREE.Mesh(new THREE.PlaneGeometry(size,size),material);mesh.position.set(x,y,z);parent.add(mesh);return mesh;
}
function labelHeight(l){return ['vm','ghost'].includes(l.kind)?44:28;}
function vmModel(vm,position,ghost=false,color='#97d6f8',px=640){
  const g=new THREE.Group();g.position.copy(position);
  const unit=studioModel(g,kit.workstation({name:vm.name,os:core.detectOS(vm),running:vm.state==='running',detail:vm.ips?.[0]||(vm.state==='running'?'No IP':'Stopped'),color,px}),ghost?3:3.6);
  // Screens turn gently towards the globe but stay readable from the front.
  unit.rotation.y=Math.max(-.42,Math.min(.42,-position.x*.011));scene.add(g);return g;
}
function selectVM(uuid){focusedZone=null;selectedVM=uuid;wake();$('#nw-three-wrap').classList.remove('nw-panel-closed');const button=host.querySelector('.nw-panel-toggle');button.textContent='Hide details';button.setAttribute('aria-expanded','true');window.NetworkUI.selectVM(uuid);
  const data=window.NetworkUI.getData(),vm=data.vms.find(v=>v.uuid===uuid);if(!vm)return;
  const panel=$('#nw-vm-panel');pathSummary(uuid);
  if(editMode){
    const title=document.createElement('h3');title.textContent='NIC editor · staged';panel.append(title);
    const hint=document.createElement('p');hint.className='hint';hint.textContent=vm.restart_needed?'Restart to apply changes. Network adapter changes take effect immediately, including while running.':'Network adapter changes take effect immediately when saved, including while running.';panel.append(hint);
    vm.nics.forEach((nic,i)=>{const label=document.createElement('label');label.textContent=`NIC ${i+1}`;const select=document.createElement('select');select.disabled=!!data.saving;data.networks.forEach(n=>{const o=document.createElement('option');o.value=n.name;o.textContent=`${n.name} · VLAN ${n.vlan||1}`;o.selected=n.name===nic.network;select.append(o);});select.onchange=()=>stageMove(uuid,i,select.value);label.append(select);panel.append(label);const mac=document.createElement('p');mac.className='hint';mac.textContent='MAC: '+(nic.mac||'assigned by server')+' (read only)';panel.append(mac);});
    if(data.editError){const error=document.createElement('p');error.className='nw-edit-error';error.textContent=data.editError;panel.append(error);}
  }
  const apply=document.createElement('button');apply.id='nw-3d-policy-apply';apply.textContent='Apply firewall draft (safe apply)';apply.disabled=data.canApplyFirewall===false;apply.onclick=()=>window.NetworkUI.applyRules?.();panel.append(apply);
}
function addLabel(text,position,kind,uuid=null,owner=null) {
  const el=document.createElement('button');el.className=`nw-label ${kind}`;el.textContent=text;el.title=text;el.setAttribute('aria-label',text);if(kind==='vm'||kind==='ghost'){if(owner?.userData.vm)el.setAttribute('data-state',owner.userData.vm.state);const [name,...ip]=text.split(' · ');el.replaceChildren();const strong=document.createElement('span'),small=document.createElement('small');strong.textContent=name;small.textContent=ip.join(' · ')||(owner?.userData.vm.ips?.[0]||'No IP');el.append(strong,small);}
  if(owner?.userData.vm){el.title=[owner.userData.vm.name,...(owner.userData.ghost?['Also connected to '+owner.userData.net]:[]),...(owner.userData.vm.ips||[]),...owner.userData.vm.nics.map(n=>n.network)].join(' · ');el.setAttribute('aria-label',el.title);}
  if(uuid)el.onclick=()=>selectVM(uuid);
  el.onpointerenter=el.onfocus=()=>{hoveredObject=owner;hover=uuid;wake();};
  el.onpointerleave=el.onblur=()=>{hoveredObject=null;hover=null;wake();};
  let icon=null;
  const device=owner?.userData.vm?core.detectOS(owner.userData.vm):kind==='shield'?'firewall':kind==='external'?'internet':kind==='equipment'?(text.startsWith('Node:')?'node':'switch'):null;
  if(device){icon=document.createElement('span');icon.className='nw-top-device';icon.innerHTML=core.deviceIcon(device,{stopped:owner?.userData.vm&&owner.userData.vm.state!=='running'});el.append(icon);}
  const leader=document.createElementNS(leaders.namespaceURI||'http://www.w3.org/2000/svg','line');leaders.append(leader);
  overlay.append(el);labels.push({el,position,kind,uuid,owner,icon,leader});
}
// Project each object's bounds independently to avoid an oversized world-axis box.
function fitBounds(){scene.updateMatrixWorld();bounds.makeEmpty();scene.traverse(o=>{if(o.isMesh&&!o.userData.noFit)bounds.expandByObject(o);});}
function sceneFitPoints(){
  scene.updateMatrixWorld();const points=[];
  scene.traverse(o=>{
    if(o.userData.noFit)return;
    if(o.isSprite){const scale=o.getWorldScale(new THREE.Vector3()),center=o.getWorldPosition(new THREE.Vector3());for(const x of [-.5,.5])for(const y of [-.5,.5])points.push(new THREE.Vector3(x*scale.x,y*scale.y,0).applyQuaternion(camera.quaternion).add(center));}
    else if(o.geometry&&(o.isMesh||o.isLine)){if(!o.isInstancedMesh)o.geometry.computeBoundingBox();const b=o.geometry.boundingBox;if(!b||b.isEmpty())return;for(const x of [b.min.x,b.max.x])for(const y of [b.min.y,b.max.y])for(const z of [b.min.z,b.max.z])points.push(new THREE.Vector3(x,y,z).applyMatrix4(o.matrixWorld));}
  });return points;
}
function fit(){
  if(mode==='top'){scheduleTopLines();return;}
  if(!camera)return;
  const w=host.clientWidth,h=host.clientHeight;if(!w||!h)return;
  fitAspect=w/h;camera.aspect=fitAspect;camera.zoom=1;camera.updateProjectionMatrix();camera.updateMatrixWorld();fitPoints=sceneFitPoints();if(!fitPoints.length)return;
  // Frame the models and the HTML captions together, refining the distance each pass.
  for(let pass=0;pass<14;pass++){
    layout(w,h);
    const ps=fitPoints.map(p=>project(p,w,h)),boxes=labels.filter(l=>!l.el.hidden).map(l=>({x:parseFloat(l.el.style.left),y:parseFloat(l.el.style.top),w:parseFloat(l.el.style.width),h:labelHeight(l)}));
    const left=Math.min(...ps.map(p=>p.x),...boxes.map(b=>b.x)),right=Math.max(...ps.map(p=>p.x),...boxes.map(b=>b.x+b.w)),top=Math.min(...ps.map(p=>p.y),...boxes.map(b=>b.y)),bottom=Math.max(...ps.map(p=>p.y),...boxes.map(b=>b.y+b.h));
    const scale=Math.max((right-left)/(w*.92),(bottom-top)/(h*.88)),distance=camera.position.distanceTo(controls.target),unit=2*distance*Math.tan(camera.fov*Math.PI/360)/h;
    const shift=new THREE.Vector3(((left+right)/2-w/2)*unit,(h/2-(top+bottom)/2)*unit,0).applyQuaternion(camera.quaternion);
    camera.position.add(shift);controls.target.add(shift);camera.position.sub(controls.target).multiplyScalar(scale).add(controls.target);
    const reach=camera.position.distanceTo(controls.target);camera.near=Math.max(1,reach*.04);camera.far=reach*5+600;camera.updateProjectionMatrix();camera.updateMatrixWorld();
  }
  const distance=camera.position.distanceTo(controls.target);controls.minDistance=distance*.2;controls.maxDistance=distance*3;layout(w,h);
}
function reset(){
  focusedZone=null;selectedVM=null;hover=null;hoveredObject=null;pathFocus=null;applyZoneFocus();colors();
  if(mode==='top'){host.scrollTop=0;host.scrollLeft=0;return;}
  if(!camera)return;
  const center=bounds.isEmpty()?new THREE.Vector3():bounds.getCenter(new THREE.Vector3());
  const extent=bounds.getSize(new THREE.Vector3()).length();
  camera.up.set(0,1,0);camera.zoom=1;controls.target.copy(center);
  camera.position.copy(center).add(new THREE.Vector3(0,62,80).normalize().multiplyScalar(extent*1.6+50));
  camera.far=Math.max(1000,extent*4+200);controls.enableRotate=true;
  controls.update();fit();wake();
}
function colors() {
  let box=$('#nw-zone-colors');if(!box || !window.NetworkUI)return;
  const data=window.NetworkUI.getData(),panel=$('#nw-vm-panel');
  if(!selectedVM){
    panel.replaceChildren(topText('h3','Network at a glance'));
    const counts=topText('div','','nw-glance-counts');
    for(const [value,name] of [[data.networks.length,'Networks'],[data.vms.filter(v=>v.nics?.some(n=>data.networks.some(z=>z.name===n.network))).length,'VMs connected'],[(data.nodes||[]).length,'Nodes'],[data.rules.length,'Firewall rules']]){
      const item=topText('div','');item.append(topText('strong',String(value)),topText('small',name));counts.append(item);
    }
    panel.append(counts,topText('p','Nodes share the virtual switch; each VLAN isolates its connected VMs.','nw-path-summary'));
    box=topText('div','');box.id='nw-zone-colors';panel.append(box);
  }
  box.replaceChildren();
  const pickerLabel=topText('label','Inspect a VM'),picker=document.createElement('select');picker.setAttribute('aria-label','Inspect a VM');
  const prompt=topText('option','Choose a VM');prompt.value='';picker.append(prompt);
  data.vms.forEach(vm=>{const option=topText('option',vm.name);option.value=vm.uuid;option.selected=vm.uuid===selectedVM;picker.append(option);});
  picker.onchange=()=>{if(picker.value)selectVM(picker.value);};pickerLabel.append(picker);box.append(pickerLabel,topText('h3','VLAN zones'));
  data.networks.forEach((n,i)=>{
    const row=topText('div','','nw-zone-row'),input=document.createElement('input'),button=document.createElement('button');
    input.type='color';input.value=prefs.colors?.[n.name]||palette[i%palette.length];input.setAttribute('aria-label','Color for '+n.name);
    input.oninput=()=>{(prefs.colors ||= {})[n.name]=input.value;savePrefs();update();};
    button.append(topText('strong',n.name),topText('small',`VLAN ${n.vlan||1} · ${data.vms.filter(v=>v.nics.some(nic=>nic.network===n.name)).length} VMs`));button.onclick=()=>focusZone(n.name);
    row.append(input,button);box.append(row);
  });
}
function pathSummary(uuid){
  const data=window.NetworkUI.getData(),vm=data.vms.find(v=>v.uuid===uuid);let p=$('#nw-vm-panel .nw-path-summary');
  if(!p){p=topText('p','','nw-path-summary');$('#nw-vm-panel').prepend(p);}
  p.textContent=vm?`${vm.name} connects to ${vm.nics.map(n=>n.network).join(', ')} on ${vm.node||'an unreported node'}, through the shared virtual switch and firewall toward Internet (logical path; reachability is not measured).`:'Nodes share the virtual switch; each VLAN isolates its connected VMs.';
}
function update() {
  drawn='';
  if(!window.NetworkUI)return;
  ensureChrome();
  if(mode==='3d'&&!ensure())return;
  const data=window.NetworkUI.getData();if(selectedVM&&!data.vms.some(v=>v.uuid===selectedVM)){selectedVM=null;pathFocus=null;}if(key!==data.key){key=data.key;prefs=readPrefs(key);update.signature='';}
  if(drag||topDrag)return;
  if(mode==='edit'){syncEditToolbar();return;}
  if(mode==='top'){renderTop(data);return;}
  const shared=new Set([unitBox,unitSphere,...edgeCache.values()]),disposed=new Set();
  scene.traverse(o=>{if(o.geometry&&!shared.has(o.geometry)&&!disposed.has(o.geometry)){o.geometry.dispose();disposed.add(o.geometry);}if(o.material&&!materialCache.has(o.material)){o.material.dispose();}});scene.clear();themed='';materialCache.forEach(m=>m.dispose());materialCache.clear();fills.clear();
  overlay.replaceChildren();leaders.replaceChildren();nodes=[];labels=[];beams=[];particles=[];lamps=[];scans=[];equipment=[];fitPoints=[];bounds.makeEmpty();
  const networks=[...data.networks].sort((a,b)=>(a.name==='default'?-1:b.name==='default'?1:(a.vlan||1)-(b.vlan||1)));
  const positions=new Map(), layerMap=new Map(), layers=core.dioramaLayout(networks,data.vms,$('#nw-stopped').checked);
  zones=layers;zoneNetworks=networks;
  const names=[...new Set([...(data.nodes||[]).map(n=>n.name),...networks.flatMap(n=>n.nodes||[n.node].filter(Boolean)),...data.vms.map(v=>v.node).filter(Boolean)])];
  const trunk=new THREE.Vector3(0,.5,9),external=new THREE.Vector3(0,16,0),ringEdge=(x,z,r,y=.34)=>{const k=r/Math.hypot(x,z);return new THREE.Vector3(x*k,y,z*k);};
  kit.lights(scene,9,false);const ground=studioModel(scene,kit.gridFloor());ground.position.y=-.05;ground.userData.noFit=true;
  const switchGroup=new THREE.Group();scene.add(switchGroup);studioModel(switchGroup,kit.switchRing({radius:9.5}));
  addLabel('Virtual switch',trunk,'equipment',null,switchGroup);
  const globeGroup=new THREE.Group();scene.add(globeGroup);
  const globe=studioModel(globeGroup,kit.worldGlobe(),7.6);globe.position.y=8.3;globe.traverse(o=>{o.userData.endpoint='any';});globe.children.at(-1).userData.noFit=true;equipment.push(globe);
  addLabel('Internet',external,'external',null,globeGroup);
  const shieldGroup=new THREE.Group();scene.add(shieldGroup);
  const guard=studioModel(shieldGroup,kit.shield(),1.9);guard.position.set(0,.5,10.4);equipment.push(guard);
  addLabel('Firewall · '+data.rules.length+' rule'+(data.rules.length===1?'':'s'),guard.position.clone(),'shield',null,shieldGroup);
  physicalGroups=[];
  core.nodeLayout(names,layers).forEach(({name,x,y,z})=>{
    const rackGroup=new THREE.Group(),node=data.nodes?.find(n=>n.name===name),status=node?(node.online?'Online':'Offline'):'Unknown';scene.add(rackGroup);
    const unit=studioModel(rackGroup,kit.nodeServer({name,status,online:!!node?.online}),3);unit.position.set(x,y,z);equipment.push(unit);
    addLabel(name+' · '+status,new THREE.Vector3(x,y,z),'node',null,rackGroup);
    cable(ringEdge(x,z,Math.hypot(x,z)-4.1),ringEdge(x,z,9.6),'#88b8d1',null,false,[]);beams.at(-1).node=name;physicalGroups.push({name,object:rackGroup});
  });
  zoneGroups=[];
  layers.forEach((layer,i)=>{
    const net=networks[i],color=prefs.colors?.[net.name]||palette[i%palette.length],origin=new THREE.Vector3(layer.x,layer.y,layer.z),group=new THREE.Group();group.position.copy(origin);scene.add(group);layerMap.set(net.name,origin);
    // Each zone owns its sector of the ring, its computers and their cables.
    const deck=studioModel(group,kit.sector({...layer.arc,color,height:.36,empty:!layer.slots.length}));deck.position.set(-layer.x,.32,-layer.z);
    const count=layer.slots.length,title=/^vlan[ -]?\d+$/i.test(net.name)?net.name:`${net.name} · VLAN ${net.vlan||1}`,mid=(layer.arc.a0+layer.arc.a1)/2;
    const status=count?`${count} VM${count===1?'':'s'}`:!$('#nw-stopped').checked&&data.vms.some(v=>v.nics.some(n=>n.network===net.name))?'No running VMs':'No VMs';
    addLabel(title+' · '+status,new THREE.Vector3(Math.sin(mid)*layer.arc.r1,.5,Math.cos(mid)*layer.arc.r1),'vlan');
    const caption=labels.at(-1);caption.zone=layer;caption.angle=mid;caption.el.style.borderColor=color;caption.el.onclick=()=>focusZone(net.name);caption.el.setAttribute('aria-pressed',String(focusedZone===net.name));
    const owned=[group];
    if(!count){const x=Math.sin(mid),z=Math.cos(mid);cable(ringEdge(x,z,9.6),ringEdge(x,z,layer.arc.r0),color,null,false,[]);beams.at(-1).zone=net.name;owned.push(beams.at(-1).line);}
    core.arrangedSlots(layer,prefs.positions,net.name).forEach(slot=>{
      const vm=data.vms.find(v=>v.uuid===slot.uuid),locationKey=vm.uuid+':'+net.name,local=core.clampSlot(slot,layer),position=origin.clone().add(new THREE.Vector3(local.x,.76,local.z)),model=vmModel(vm,position,slot.ghost,color,data.vms.length>40?400:640);
      model.userData={vm,net:net.name,locationKey,layer,origin,ghost:slot.ghost};nodes.push(model);if(!slot.ghost)positions.set(vm.uuid,[position]);
      const pending=data.pending?.includes(vm.uuid);
      const name=Array.from(vm.name),short=name.length>22?name.slice(0,22).join('')+'…':vm.name;
      addLabel(short+' · '+(vm.ips?.join(', ')||'No IP'),position,slot.ghost?'ghost':'vm',vm.uuid,model);
      if(pending)labels.at(-1).el.classList.add('pending');
      const beamStart=beams.length,particleStart=particles.length;
      // A straight cable from the shared switch to the edge of the computer's disk.
      cable(ringEdge(position.x,position.z,9.6),ringEdge(position.x,position.z,Math.hypot(position.x,position.z)-4.2,.74),color,vm,pending,[]);beams.at(-1).zone=net.name;
      owned.push(model,...beams.slice(beamStart).map(b=>b.line),...particles.slice(particleStart).map(p=>p.mesh));
    });
    zoneGroups.push({name:net.name,objects:owned});
  });
  if(layers.length){
    if($('#nw-lines').checked){const ends=end=>{if(end==='any')return [external];if(layerMap.has(end))return [layerMap.get(end).clone().add(new THREE.Vector3(0,2,0))];return data.vms.filter(v=>core.matches(end,{vm:v,ips:v.ips||[],networks:v.nics.map(n=>n.network)},data.groups.members)).flatMap(v=>positions.get(v.uuid)?.slice(0,1)||[]);};
      for(const rule of data.rules)for(const a of ends(rule.src))for(const b of ends(rule.dst)){if(a.distanceTo(b)<.1)continue;const from=a.clone().add(new THREE.Vector3(0,1.5,0)),to=b.clone().add(new THREE.Vector3(0,1.5,0)),mid=from.clone().lerp(to,.5);mid.y+=3;const curve=new THREE.QuadraticBezierCurve3(from,mid,to);const line=tube(curve,rule.action==='allow'?'#81f2bd':'#f47680',rule.enabled===false?.16:.6,.035);beams.push({curve,line,rule:true});}
    }
  }
  fitBounds();tickers=[];scene.traverse(o=>{if(o.userData.tick)tickers.push(o);});
  applyZoneFocus();
  syncEditToolbar();if(selectedVM&&data.vms.some(v=>v.uuid===selectedVM))selectVM(selectedVM);colors();const signature=JSON.stringify(layers.map(l=>[l.x,l.y,l.z,l.w,l.d]));if(signature!==update.signature){update.signature=signature;reset();}wake();
}
function project(p,w,h){const v=p.clone().project(camera);return {x:(v.x+1)*w/2,y:(1-v.y)*h/2,visible:v.z>-1&&v.z<1};}
// Project mesh corners only: glow sprites and cables are not part of a device's base.
function modelScreenBox(model,w,h){
  const points=[];
  model.traverse(o=>{if(!o.isMesh)return;if(!o.isInstancedMesh)o.geometry.computeBoundingBox();const b=o.geometry.boundingBox;if(!b||b.isEmpty())return;
    for(const x of [b.min.x,b.max.x])for(const y of [b.min.y,b.max.y])for(const z of [b.min.z,b.max.z])points.push(project(new THREE.Vector3(x,y,z).applyMatrix4(o.matrixWorld),w,h));
  });
  const xs=points.map(p=>p.x),ys=points.map(p=>p.y);
  return {x:Math.min(...xs),y:Math.min(...ys),w:Math.max(...xs)-Math.min(...xs),h:Math.max(...ys)-Math.min(...ys),visible:points.some(p=>p.visible)};
}
function layout(w,h) {
  host.setAttribute('data-view',mode);scene.updateMatrixWorld();camera.updateMatrixWorld();
  const models=labels.filter(l=>l.owner).map(l=>({l,box:modelScreenBox(l.owner,w,h)}));
  const points=[],stepTop=Math.min(...models.filter(m=>['external','shield','equipment'].includes(m.l.kind)).map(m=>m.box.y));
  for(const l of labels){
    l.el.hidden=true;l.leader.setAttribute('visibility','hidden');
    // VM names are printed on the cubes; a caption appears for the pointed, selected or pending one.
    if(l.kind==='node'&&l.owner!==hoveredObject)continue;
    // On a phone the centre captions would cover the computers; they appear on touch.
    if(w<560&&['external','shield','equipment'].includes(l.kind)&&l.owner!==hoveredObject)continue;
    if(l.uuid&&l.uuid!==hover&&l.uuid!==selectedVM&&l.owner!==hoveredObject&&!l.el.classList.contains('pending'))continue;
    if(!l.zone&&!$('#nw-labels').checked&&(!l.uuid||l.uuid!==hover)&&(!l.owner||l.owner!==hoveredObject))continue;
    let anchor=project(l.position,w,h),depth=-l.position.clone().applyMatrix4(camera.matrixWorldInverse).z;
    if(l.owner){
      const box=models.find(m=>m.l===l).box;
      anchor={x:box.x+box.w/2,y:box.y+box.h,visible:box.visible};
      depth=-new THREE.Box3().setFromObject(l.owner).getCenter(new THREE.Vector3()).applyMatrix4(camera.matrixWorldInverse).z;
    }
    l.anchor=anchor;if(!anchor.visible)continue;
    const lines=l.kind==='vm'||l.kind==='ghost'?[[l.el.children[0].textContent,12],[l.el.children[1].textContent,12]]:[[l.el.textContent,12]];
    const width=Math.max(40,...lines.map(([text,size])=>{ctx.font=`600 ${size}px system-ui`;return (ctx.measureText?ctx.measureText(text).width:text.length*size*.62)*(l.zone?1.08:1)+20;}));
    // The globe, shield and switch have fixed spots; a zone name sits just outside its sector.
    const own=l.owner&&models.find(m=>m.l===l).box,high=labelHeight(l),box={x:anchor.x-width/2,y:anchor.y+3,w:width,h:high};let prefer=null;
    if(l.kind==='external'&&own){anchor.x=own.x+own.w*.16;anchor.y=own.y+own.h*.24;prefer={x:anchor.x-width-12,y:anchor.y-high};}
    else if(l.kind==='shield'&&own){anchor.x=own.x+own.w;anchor.y=own.y+own.h*.5;prefer={x:anchor.x+10,y:anchor.y-high/2};}
    else if(l.kind==='equipment'&&own){anchor.x=own.x+own.w*.06;anchor.y=own.y+own.h*.7;prefer={x:own.x-width*.35,y:anchor.y};}
    else if(l.zone)prefer={x:anchor.x-width/2+Math.sin(l.angle)*(width/2+8),y:anchor.y-high/2+Math.cos(l.angle)*(high/2+8)};
    points.push({l,box,prefer,fixed:!!own&&!!prefer,depth,active:!!l.owner&&(l.owner===hoveredObject||!!l.uuid&&(l.uuid===hover||l.uuid===selectedVM))});
  }
  const order=[...points].sort((a,b)=>Number(b.active)-Number(a.active)||a.depth-b.depth);
  const obstacles=[{x:0,y:0,w,h:58},{x:0,y:h-36,w,h:36},...models.filter(m=>m.box.visible&&m.l.kind!=='equipment').map(m=>m.box)];
  const placed=core.placeLabels(order.map(p=>({x:p.box.x+p.box.w/2,y:p.box.y,w:p.box.w,h:p.box.h,prefer:p.prefer,fixed:p.fixed,p})),w,h,obstacles);
  for(const item of placed){
    const {l,active}=item.p,box=item.box||item.p.box;l.height=box.h;
    const anchor=l.anchor;l.leader.setAttribute('visibility','visible');
    for(const [k,v] of Object.entries({x1:anchor.x,y1:anchor.y,x2:Math.max(box.x,Math.min(box.x+box.w,anchor.x)),y2:Math.max(box.y,Math.min(box.y+box.h,anchor.y))}))l.leader.setAttribute(k,String(v));
    l.el.hidden=false;l.el.classList.toggle('nw-label-active',active);
    const id=hover||selectedVM,vm=window.NetworkUI.getData().vms.find(v=>v.uuid===id);
    const network=l.owner?.userData.net||(l.zone?zoneNetworks[zones.indexOf(l.zone)]?.name:null);
    const dim=vm?(l.uuid?l.uuid!==id:network?!vm.nics.some(n=>n.network===network):false):focusedZone&&network&&network!==focusedZone;
    l.el.style.opacity=dim?'.25':'1';l.el.style.zIndex=active?'10000':'5';
    Object.assign(l.el.style,{width:box.w+'px',height:box.h+'px',left:box.x+'px',top:box.y+'px'});
  }

}
function draw(time=0) {
  frame=0;if(mode==='top'){drawTopLines();return;}if(!active())return;
  const w=host.clientWidth,h=host.clientHeight;if(!w||!h)return;
  if(renderer.domElement.width!==Math.round(w*renderer.getPixelRatio())||renderer.domElement.height!==Math.round(h*renderer.getPixelRatio())){renderer.setSize(w,h,false);composer?.setPixelRatio(renderer.getPixelRatio());composer?.setSize(w,h);}
  if(Math.abs(fitAspect-w/h)>.001)fit();
  for(const p of particles){p.mesh.visible=$('#nw-traffic').checked;if(p.mesh.visible)p.mesh.position.copy(p.curve.getPoint(motion.matches?p.offset:(time/1000*p.speed+p.offset)%1));}
  const focus=hover||selectedVM;if(pathFocus!==focus){pathFocus=focus;applyZoneFocus();pathSummary(focus);}
  const light=document.documentElement?.dataset.theme==='light';
  const theme=light?'light':'dark';
  if(themed!==theme){themed=theme;scene.background?.dispose?.();scene.background=light?null:new THREE.Color(0x0d1226);renderer.toneMappingExposure=light?1.3:1;kit.applyTheme(scene,light);}
  const seconds=motion.matches?0:time/1000,flowing=$('#nw-traffic').checked&&!motion.matches;
  for(const o of tickers){if(o.userData.dimmed)continue;o.userData.tick(seconds);if(o.material?.uniforms?.flow)o.material.uniforms.flow.value=flowing&&o.userData.flows?1:0;}
  scene.traverse(o=>{const m=o.material;if(o.userData.kit||!m?.color||m.map)return;
    if(!themeColors.has(m))themeColors.set(m,m.color.clone());
    m.color.copy(themeColors.get(m));if(light){const hsl={};m.color.getHSL(hsl);m.color.setHSL(hsl.h,Math.min(.75,hsl.s),Math.min(.38,hsl.l));}
  });
  if(composer&&!light)composer.render();else renderer.render(scene,camera);
  layout(w,h);
  // Drop the glow on machines that cannot keep up with it.
  if(bloom?.enabled&&lastDraw&&time-lastDraw>34&&time-lastDraw<500){if(++slow>45)bloom.enabled=false;}else slow=Math.max(0,slow-1);lastDraw=time;
  if(!motion.matches&&(tickers.length||particles.length))frame=requestAnimationFrame(draw);
}
function wake(){if(mode==='top'){scheduleTopLines();return;}if(active()&&!frame)frame=requestAnimationFrame(draw);else if(!active()&&frame){cancelAnimationFrame(frame);frame=0;}}
function pick(event){const r=renderer.domElement.getBoundingClientRect();pointer.set((event.clientX-r.left)/r.width*2-1,-(event.clientY-r.top)/r.height*2+1);ray.setFromCamera(pointer,camera);let hit=ray.intersectObjects(nodes,true).find(h=>h.object.isMesh);if(!hit)return;let node=hit.object;while(node&&!node.userData.vm)node=node.parent;return node;}
function editToolbar(){
  const bar=document.createElement('div');bar.className='nw-edit-tools';
  for(const [id,text,fn] of [['nw-3d-edit','Edit 3D',()=>{if(editMode){if(window.NetworkUI.getData().pending?.length&&!window.confirm('Discard staged NIC changes and exit Edit?'))return;window.NetworkUI.discardEdit?.();}else window.NetworkUI.beginEdit?.();editMode=!!window.NetworkUI.getData().editing;editHintDismissed=false;update();}],['nw-3d-save','Save',async()=>{const saving=window.NetworkUI.saveEdit?.();update();await saving;editMode=!!window.NetworkUI.getData().editing;update();}],['nw-3d-discard','Discard',()=>{window.NetworkUI.discardEdit?.();editMode=false;update();}]]){const b=document.createElement('button');b.id=id;b.textContent=text;b.onclick=fn;bar.append(b);}
  const status=document.createElement('span');status.id='nw-3d-status';status.setAttribute('role','status');bar.append(status);host.append(bar);
  sceneGuide();
  $('#nw-view-3d').textContent='3D layers';const heading=$('#nw-vm-panel').querySelector('h3');if(heading)heading.textContent='VLAN zones';
  host.querySelector('.nw-scene-hint').textContent='Click a VM for details · Drag empty space to orbit · Scroll to zoom';
}
function syncEditToolbar(){const data=window.NetworkUI.getData();editMode=!!data.editing;host.classList.toggle('nw-editing',editMode);if(renderer)renderer.domElement.style.cursor='';host.querySelector('.nw-edit-guide').hidden=!editMode||editHintDismissed;$('#nw-3d-status').textContent=data.editError||(editMode?`${data.pending?.length||0} VM changes pending`: '');$('#nw-3d-edit').textContent=editMode?'Exit Edit':'Edit 3D';$('#nw-3d-edit').setAttribute('aria-pressed',String(editMode));$('#nw-3d-edit').disabled=data.canEdit===false||!!data.saving;for(const id of ['nw-3d-save','nw-3d-discard']){$('#'+id).hidden=!editMode;$('#'+id).disabled=!!data.saving;}}
function sceneGuide(){
  const guide=document.createElement('div');guide.className='nw-edit-guide';guide.hidden=true;
  const text=document.createElement('span');text.textContent='Drag a VM to another zone to move its network · Shift+drag between VMs to create a firewall rule · Save when done';guide.append(text);
  const close=document.createElement('button');close.textContent='×';close.setAttribute('aria-label','Dismiss edit instructions');close.onclick=()=>{editHintDismissed=true;guide.hidden=true;wake();};guide.append(close);host.append(guide);
  const legend=document.createElement('div');legend.className='nw-scene-legend';legend.setAttribute('aria-label','Topology legend');
  // Folded to one small chip by default so it never covers the scene; click to open.
  legend.classList.add('folded');const legendToggle=document.createElement('button');legendToggle.type='button';legendToggle.className='nw-legend-toggle';legendToggle.textContent='Legend ▸';legendToggle.setAttribute('aria-expanded','false');
  legendToggle.onclick=()=>{const open=legend.classList.toggle('folded')===false;legendToggle.textContent=open?'Legend ▾':'Legend ▸';legendToggle.setAttribute('aria-expanded',String(open));wake();};legend.append(legendToggle);
  for(const [symbol,text,kind] of [['▧','Zone color = VLAN','zone'],['━ •','Pipe + moving light = traffic','traffic'],['▣','Green screen = running · gray = stopped','state'],['━ ━','Green / red = firewall allow / block','rules'],['◎','Globe = external network','external']]){const row=document.createElement('div'),icon=document.createElement('span');icon.className='nw-key-'+kind;icon.textContent=symbol;row.append(icon,document.createTextNode(text));legend.append(row);}const devices=document.createElement('div');devices.className='nw-device-legend-wrap';devices.innerHTML=core.deviceLegend();legend.append(devices);host.append(legend);
  const toolbar=$('.nw-view-tools');
  for(const [title,ids] of [['View',['nw-view-3d','nw-view-top','nw-view-edit','nw-reset']],['Show',['nw-labels','nw-traffic','nw-lines','nw-stopped']]]){const group=document.createElement('div');group.className='nw-tool-group';group.setAttribute('role','group');group.setAttribute('aria-label',title);const name=document.createElement('span');name.className='nw-tool-title';name.textContent=title;group.append(name);for(const id of ids){const el=$('#'+id);group.append(el.closest('label')||el);}toolbar.append(group);}
}
// Ray-test every floor at its own height, choosing the visible front hit.
function floorPoint(e, fallback=false){
  pick(e);const candidates=[];
  zones.forEach((z,i)=>{
    plane.set(new THREE.Vector3(0,1,0),-(z.y+.76));
    const p=ray.ray.intersectPlane(plane,new THREE.Vector3());
    if(p&&core.zoneAt([z],p)===0)candidates.push({p,i,d:p.distanceToSquared(ray.ray.origin)});
  });
  candidates.sort((a,b)=>a.d-b.d);
  if(candidates.length)return intersection.copy(candidates[0].p);
  if(fallback&&drag){plane.set(new THREE.Vector3(0,1,0),-(drag.node.userData.layer.y+.76));return ray.ray.intersectPlane(plane,intersection);}
  return null;
}
function applyZoneFocus(){
  const id=hover||selectedVM,vm=window.NetworkUI?.getData().vms.find(v=>v.uuid===id);
  const fade=(object,dim)=>object.traverse(o=>{
    if(!o.material)return;
    if(materialCache.has(o.material))o.material=o.material.clone();
    const m=o.material;if(!focusBase.has(m))focusBase.set(m,{opacity:m.opacity,depthWrite:m.depthWrite,transparent:m.transparent});
    const base=focusBase.get(m);o.userData.dimmed=!!dim;
    if(m.uniforms?.fade)m.uniforms.fade.value=dim?.3:1;
    m.opacity=base.opacity*(dim?.3:1);if(m.transparent!==(base.transparent||!!dim)){m.transparent=base.transparent||!!dim;m.needsUpdate=true;}m.depthWrite=dim?false:base.depthWrite;
  });
  for(const l of labels)if(l.zone)l.el.setAttribute('aria-pressed',String(zoneNetworks[zones.indexOf(l.zone)]?.name===focusedZone));
  for(const zone of zoneGroups)for(const object of zone.objects)fade(object,vm?!vm.nics.some(n=>n.network===zone.name):focusedZone&&zone.name!==focusedZone);
  for(const node of nodes)fade(node,vm?node.userData.vm.uuid!==id:focusedZone&&node.userData.net!==focusedZone);
  for(const node of physicalGroups)fade(node.object,vm&&vm.node!==node.name);
  for(const beam of beams)if(beam.line)fade(beam.line,vm?(beam.vm?beam.vm.uuid!==id:beam.node?beam.node!==vm.node:beam.zone?!vm.nics.some(n=>n.network===beam.zone):!!beam.rule):focusedZone&&beam.zone&&beam.zone!==focusedZone);
}
function focusZone(name){
  if(mode==='top'){const index=core.topViewLayout(window.NetworkUI.getData().networks,window.NetworkUI.getData().vms).findIndex(z=>z.network.name===name);topBoard.querySelectorAll('.nw-top-zone')[index]?.scrollIntoView?.({block:'nearest'});return;}
  if(focusedZone===name){reset();return;}
  const i=zoneNetworks.findIndex(n=>n.name===name);if(i<0)return;
  hover=null;selectedVM=null;pathFocus=null;focusedZone=name;colors();applyZoneFocus();
  const target=new THREE.Vector3(zones[i].x,zones[i].y+1,zones[i].z),delta=target.clone().sub(controls.target);
  camera.position.add(delta);controls.target.copy(target);controls.update();wake();
}
function targetAt(e){
  const node=pick(e);if(node)return `vm:${node.userData.vm.name}`;
  if(ray.intersectObjects(equipment,true).some(h=>h.object.userData.endpoint==='any'))return 'any';
  if(!floorPoint(e))return null;const i=core.zoneAt(zones,intersection);return i<0?null:zoneNetworks[i].name;
}
function down(e){if(e.button!==0)return;const node=pick(e);if(!node)return;e.stopImmediatePropagation?.();if(!editMode || window.NetworkUI.getData().saving)return;controls.enabled=false;drag={node,x:e.clientX,y:e.clientY,moved:false,rule:e.shiftKey,original:node.position.clone()};renderer.domElement.setPointerCapture(e.pointerId);}
function move(e){if(!drag){const node=pick(e),next=node?.userData.vm.uuid || null;const hit=ray.intersectObjects(equipment,true)[0]?.object;const object=node||labels.find(l=>l.owner&&hit&&l.owner.getObjectById(hit.id))?.owner||null;if(object!==hoveredObject){hoveredObject=object;wake();}renderer.domElement.style.cursor=node&&editMode?'grab':'';if(next!==hover){hover=next;wake();}return;}
  if(Math.hypot(e.clientX-drag.x,e.clientY-drag.y)<5 && !drag.moved)return;
  drag.moved=true;
  if(floorPoint(e,true)){
    const n=drag.node;
    if(drag.rule){if(rulePreview){scene.remove(rulePreview);rulePreview.geometry.dispose();rulePreview.material.dispose();}const g=new THREE.BufferGeometry().setFromPoints([n.position,intersection.clone()]);rulePreview=new THREE.Line(g,new THREE.LineDashedMaterial({color:'#d0dbea',dashSize:.3,gapSize:.2}));rulePreview.computeLineDistances();scene.add(rulePreview);}
    else n.position.copy(intersection);
    wake();
  }
}
function finishDrag(save=true){if(!drag)return;const {node,moved,original,rule}=drag;drag=null;controls.enabled=true;
  if(rulePreview){scene.remove(rulePreview);rulePreview.geometry.dispose();rulePreview.material.dispose();rulePreview=null;}
  if(moved&&save&&!rule){(prefs.positions ||= {})[node.userData.locationKey]={x:node.position.x-node.userData.origin.x,z:node.position.z-node.userData.origin.z};savePrefs();}else if(moved)node.position.copy(original);
}
function stageMove(uuid,index,network){window.NetworkUI.stageNic?.(uuid,index,network);update();selectVM(uuid);}
function chooseNic(vm,network){
  if(vm.nics.length===1){stageMove(vm.uuid,0,network);return;}
  selectVM(vm.uuid);const panel=$('#nw-vm-panel'),box=document.createElement('div');box.className='nw-nic-choice';const title=document.createElement('p');title.textContent='Choose the NIC to move to '+network;box.append(title);
  vm.nics.forEach((nic,i)=>{const b=document.createElement('button');b.textContent=`NIC ${i+1} · ${nic.network} · ${nic.mac||'auto'}`;b.onclick=()=>stageMove(vm.uuid,i,network);box.append(b);});panel.prepend(box);
}
function up(e){if(!drag)return;const {node,moved,rule}=drag;
  if(!moved){finishDrag(false);selectVM(node.userData.vm.uuid);wake();return;}
  if(rule){const target=targetAt(e),draft=core.draftRuleFromDrag(node.userData.vm,target);finishDrag(false);if(draft)window.NetworkUI.openRule?.(draft.src,draft.dst);update();return;}
  const i=core.zoneAt(zones,node.position),network=zoneNetworks[i]?.name;
  if(network&&network!==node.userData.net){finishDrag(false);update();chooseNic(node.userData.vm,network);wake();return;}
  else if(network){const {layer,origin}=node.userData,p=core.clampSlot({x:node.position.x-origin.x,z:node.position.z-origin.z},layer);node.position.x=origin.x+p.x;node.position.z=origin.z+p.z;finishDrag();}
  else finishDrag(false);
  update();wake();
}
rendererClickSetup();
function rendererClickSetup(){document.addEventListener('keydown',e=>{if(e.key==='Escape'&&drag){finishDrag(false);update();wake();}});host.addEventListener('click',e=>{if(!editMode&&renderer&&e.target===renderer.domElement){const node=pick(e);if(node)selectVM(node.userData.vm.uuid);else if(floorPoint(e)){const i=core.zoneAt(zones,intersection);if(i>=0)focusZone(zoneNetworks[i].name);}}});}
function setView(next){
  if(!['3d','top','edit'].includes(next))next='3d';
  if(drag)finishDrag(false);if(ntopoEditing()&&!editMode)return;
  mode=next;try{localStorage.setItem('nw-topology-view',next);}catch{/* Session view still works. */}
  host.classList.toggle('nw-mode-top',next==='top');
  $('#nw-legacy').hidden=next!=='edit';$('#nw-three-wrap').hidden=next==='edit';
  for(const [id,view] of [['nw-view-3d','3d'],['nw-view-top','top'],['nw-view-edit','edit']])$('#'+id).setAttribute('aria-pressed',String(next===view));
  host.setAttribute('data-view',next);topBoard.hidden=next!=='top';
  if(next!=='edit'){update();reset();}else window.drawTopology?.();wake();
}
function ntopoEditing(){if(!editMode&&$('#topo-edit-tools').hidden===false){window.alert('Save or cancel the topology draft before switching views.');return true;}return false;}
$('#nw-view-3d').onclick=()=>setView('3d');$('#nw-view-top').onclick=()=>setView('top');$('#nw-view-edit').onclick=()=>setView('edit');$('#nw-reset').onclick=reset;
for(const id of ['nw-labels','nw-traffic','nw-lines','nw-stopped'])$('#'+id).onchange=()=>{update();fit();wake();};
new MutationObserver(wake).observe($('#page-network'),{attributes:true,attributeFilter:['class']});
new MutationObserver(wake).observe($('#tab-net-topology'),{attributes:true,attributeFilter:['class']});
document.addEventListener('visibilitychange',wake);motion.addEventListener('change',wake);
if(document.documentElement)new MutationObserver(wake).observe(document.documentElement,{attributes:true,attributeFilter:['data-theme']});
// The page refreshes every few seconds: rebuild the 3D scene only when something in it changed.
const sceneKey=()=>{const d=window.NetworkUI.getData();return JSON.stringify([d.nodes,d.networks,d.vms,d.rules,d.groups,d.key,d.editing,d.editError,d.saving,d.canEdit,d.canApplyFirewall,d.pending]);};
function refresh(){if(mode!=='3d'||!renderer||!window.NetworkUI||drag){update();return;}const next=sceneKey();if(next===drawn){wake();return;}update();drawn=next;}
window.Network3D={update:refresh,colors,dragging:()=>Boolean(drag||topDrag)};
let initialView='3d';try{initialView=localStorage.getItem('nw-topology-view')||'3d';}catch{/* 3D is the storage-free default. */}
setView(initialView);
