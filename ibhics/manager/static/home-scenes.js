/* Original SVG scenes. Presentation only; deterministic, DOM-free plain model in / markup out. */
(function (root) {
  'use strict';
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const finite = n => typeof n === 'number' && Number.isFinite(n);
  const number = n => finite(n) ? Number(n.toFixed(1)).toLocaleString('en-US') : '—';
  const percent = (a,b) => finite(a) && finite(b) && b > 0 ? Math.max(0,Math.min(100,a/b*100)) : null;
  const truncate = (s, max) => { s = String(s ?? ''); return s.length > max ? s.slice(0,max-1)+'…' : s; };
  const short = (s, max = 16) => esc(truncate(s, max));
  const nodes = m => (m.cluster?.members || []).filter(n => n.role === 'compute');
  const label = n => n.display_name || n.name || 'Unnamed node';
  const sorted = m => [...(m.vms || [])].sort((a,b) => Number(b.state === 'running')-Number(a.state === 'running') || String(a.name || '').localeCompare(String(b.name || ''),'en'));
  // Scene namespaces avoid collisions across the three scenes; instanceId allows repeated instances.
  function id(kind,m) { let h=2166136261; for (const c of JSON.stringify(m.instanceId || "overview")) h=Math.imul(h^c.charCodeAt(0),16777619); return `hs-${kind}-${(h>>>0).toString(36)}`; }
  function defs(key) { return `<defs>${['metal','side','glass','slab'].map((name,i)=>`<linearGradient id="${key}-${name}" x2="${i%2?'0':'1'}" y2="1"><stop class="hs-${name}-start"/><stop offset="1" class="hs-${name}-end"/></linearGradient>`).join('')}</defs>`; }
  const text = (x,y,s,cls='') => `<text x="${x}" y="${y}" class="${cls}">${esc(s)}</text>`;
  const path = (d,cls='hs-wire') => `<path d="${d}" class="${cls}"/>`;
  function svg(key,w,h,title,body) { return `<svg class="home-scene" viewBox="0 0 ${w} ${h}" role="img" aria-labelledby="${key}-title"><title id="${key}-title">${esc(title)}</title>${defs(key)}${body}</svg>`; }
  function box(key,x,y,w,d,h,cls='') {
    return `<g class="hs-box ${cls}" transform="translate(${x} ${y})"><path d="M0 0l${w} ${w/2} ${d} ${-d/2} ${-w} ${-w/2}Z" fill="url(#${key}-metal)"/><path d="M0 0v${h}l${w} ${w/2}v${-h}Z" fill="url(#${key}-side)"/><path d="M${w} ${w/2}v${h}l${d} ${-d/2}v${-h}Z" fill="url(#${key}-glass)"/></g>`;
  }
  function cube(key,x,y,vm,ghost=false) {
    const live=vm?.state==='running';
    return `<g class="hs-vm ${live?'hs-live':'hs-dim'} ${ghost?'hs-ghost':''}"><title>${esc(vm?.name || 'No VMs yet')}</title>${box(key,x,y,45,45,46)}<g transform="translate(${x+7} ${y+19}) skewY(26.565)">${/windows|^win/i.test(vm?.os_type || '')?'<path class="hs-glyph" d="M0 0h9v9H0Zm12 0h9v9h-9ZM0 12h9v9H0Zm12 0h9v9h-9Z"/>':'<path class="hs-terminal" d="m1 1 8 7-8 7m12 1h10"/>'}</g>${text(x+48,y+50,ghost?'':truncate(vm?.name || 'Unnamed VM',6),'hs-vm-name')}</g>`;
  }
  function server(key,x,y,small=false) {
    let b=box(key,x,y,170,145,38);
    // Open chassis: motherboard and traces are laid on an exact 2:1 isometric plane.
    b+=`<g transform="translate(${x+12} ${y}) matrix(1 .5 1 -.5 0 0)"><rect width="145" height="120" rx="4" class="hs-board"/>`;
    for(let i=0;i<7;i++) b+=path(`M${15+i*17} 5v${20+i*7}H130`,'hs-trace');
    b+='<rect x="43" y="40" width="40" height="36" class="hs-cpu"/><rect x="50" y="47" width="26" height="22" class="hs-chip"/>';
    for(let i=0;i<6;i++) b+=`<rect x="${15+i*18}" y="${i<3?89:12}" width="12" height="25" class="hs-dimm"/>`;
    b+='</g>';
    for(let i=0;i<5;i++) b+=`<g transform="translate(${x+9+i*29} ${y+12+i*14.5}) skewY(26.565)"><rect width="25" height="21" rx="2" class="hs-drive"/><path d="M4 6h17M4 10h17M4 14h12" class="hs-vent"/><circle cx="21" cy="17" r="1.5" class="hs-led"/></g>`;
    for(let i=0;i<2;i++) b+=`<g transform="translate(${x+201+i*43} ${y+76-i*21.5}) matrix(1 -.5 0 1 0 0)"><circle r="16" class="hs-fan-case"/><g class="hs-fan">${[0,90,180,270].map(a=>`<path transform="rotate(${a})" d="M0 0Q-15-5-9-13Q3-16 0 0" class="hs-blade"/>`).join('')}</g><circle r="3" class="hs-led"/></g>`;
    b+=`<g transform="translate(${x+268} ${y+34}) skewY(-26.565)"><rect width="31" height="18" class="hs-drive"/><path d="M4 3h8v9H4Zm15 0h8v9h-8Z" class="hs-port"/></g>`;
    b+=path(`M${x+274} ${y+49}q25 28 65 22m-51-29q35 26 70 16`,'hs-cable');
    for(const [ex,ey] of [[x-6,y+2],[x+309,y+4]]) b+=`<g transform="translate(${ex} ${ey})"><rect width="9" height="39" rx="2" class="hs-ear"/><path d="M2 7h12v23H2" class="hs-handle"/></g>`;
    return `<g class="hs-server${small?' hs-small-server':''}">${b}</g>`;
  }
  function compute(m={}) {
    const key=id('compute',m), vms=sorted(m), shown=vms.slice(0,4), ns=nodes(m), t=m.totals||{};
    let b='';
    for(let i=0;i<6;i++) { const d=`M${220+i*19} 395l-75 38h-65M${420+i*22} 365l78 39h72`; b+=path(d,'hs-trace')+path(d,'hs-flow'); }
    b+=server(key,255,305);
    for(let i=0;i<3;i++) b+=path(`M${355+i*40} ${334-i*20}v-106`,'hs-conduit')+path(`M${355+i*40} ${334-i*20}v-106`,'hs-flow');
    b+=`<g class="hs-hypervisor">${box(key,235,221,180,160,20)}<path d="M235 221l180 90 160-80-180-90Z" fill="url(#${key}-slab)"/>${text(251,244,'HYPERVISOR','hs-edge-left')}${text(429,325,'HYPERVISOR','hs-edge-right')}</g>`;
    const positions=[[267,121],[359,75],[451,121],[359,167]];
    (shown.length?shown:[null,null]).forEach((vm,i)=>{ const [x,y]=positions[i], d=`M415 287v-18Q415 255 ${x+45} 247Q${x+45} 240 ${x+45} ${y+66}`; b+=path(d,'hs-conduit')+(vm?.state==='running'?path(d,'hs-flow'):'')+cube(key,x,y,vm,!vm); });
    b+=path('M191 84h-9v107h9M191 214h-9v50h9M191 298h-9v74h9','hs-bracket');
    b+=text(10,112,'Virtual machines','hs-label')+text(10,134,Array.isArray(m.vms)?`${vms.filter(v=>v.state==='running').length} running`:'','hs-note');
    b+=text(10,230,'Hypervisor','hs-label')+text(10,251,m.hypervisor||'KVM','hs-note');
    b+=text(10,320,'Physical hardware','hs-label')+text(10,342,`${Array.isArray(m.cluster?.members)?ns.length+' node'+(ns.length===1?'':'s'):''}${t.cpus>0?' · '+t.cpus+' threads':''}`,'hs-note');
    if(vms.length>4) b+=text(460,83,`+${vms.length-4} more`,'hs-chip-text');
    if(!vms.length) b+=text(350,63,'No VMs yet','hs-label');
    return svg(key,660,455,'Compute: virtual machines, hypervisor and physical hardware. '+(shown.length?shown.map(v=>(v.name||'Unnamed VM')+' · '+(v.state==='running'?'running':'stopped')).join('; '):'No VMs yet'),b);
  }
  function network(m={}) {
    const key=id('network',m), ns=nodes(m), nets=m.networks||[];
    const ends=[...ns.map(n=>({name:label(n),note:n.healthy?'Online node':'Offline node',offline:!n.healthy})),...nets.slice(0,4).map(n=>({name:n.name,note:n.vlan!=null?`VLAN ${n.vlan}`:'Untagged network'})),{name:m.uplink?'Uplink / Internet':'LAN',note:m.uplink?'External connection':'Local connectivity'}];
    const left=ends.filter((_,i)=>i%2===0),right=ends.filter((_,i)=>i%2===1);
    const sceneHeight=Math.max(455, 110 + (left.length-1)*65);
    let b='';
    ends.forEach((e,i)=>{const side=i%2, list=side?right:left, row=Math.floor(i/2), x=side?510:10, y=45+row*((sceneHeight-145)/Math.max(1,list.length-1)), ex=side?x:x+140;
      const d=`M330 284C${side?450:210} 295 ${side?420:240} ${y+32} ${ex} ${y+32}`;
      b+=`<g class="${e.offline?'hs-offline':''}"><title>${esc(e.name+' · '+e.note)}</title>${[-4,0,4].map(o=>`<g transform="translate(0 ${o})">${path(d,'hs-stream')}${e.offline?'':path(d,'hs-flow')}</g>`).join('')}<path d="M${x} ${y+55}l70 16 70-16v8l-70 17-70-17Z" class="hs-pad"/><rect x="${x}" y="${y}" width="140" height="57" rx="9" fill="url(#${key}-glass)" class="hs-tile"/>${text(x+12,y+23,truncate(e.name||'Unnamed',16),'hs-end-name')}${text(x+12,y+43,e.note,'hs-note')}</g>`;
    });
    [310,295,280].forEach((y,i)=>{b+=`<ellipse cx="330" cy="${y}" rx="79" ry="28" fill="url(#${key}-${i===2?'slab':'side'})" class="hs-hub"/>`;});
    b+=path('M330 255V183','hs-conduit')+path('M330 255V183','hs-flow');
    const dots=[[330,60],[286,79],[374,79],[260,118],[307,111],[353,111],[400,118],[278,161],[330,145],[382,161],[300,195],[360,195],[330,214]];
    b+='<g aria-hidden="true" class="hs-mesh">';
    dots.forEach(([x,y],i)=>{dots.slice(i+1).forEach(([xx,yy],j)=>{if((i+j)%3===0||Math.hypot(x-xx,y-yy)<60)b+=path(`M${x} ${y}L${xx} ${yy}`,'hs-mesh-line');});});
    b+=dots.map(([x,y])=>`<circle cx="${x}" cy="${y}" r="4" class="hs-led"/>`).join('')+'</g>';
    if(nets.length>4)b+=text(282,sceneHeight-14,`+${nets.length-4} more networks`,'hs-note');
    if(!nets.length)b+=text(260,sceneHeight-14,'No networks reported','hs-note');
    return svg(key,660,sceneHeight,'Network: '+ends.map(e=>e.name+' · '+e.note).join('; '),b);
  }
  function ring(value,title) {
    const p=finite(value)?Math.max(0,Math.min(100,value)):null;
    return `<span class="hs-meter"><svg viewBox="0 0 44 44" aria-hidden="true"><circle cx="22" cy="22" r="18" class="hs-meter-track"/><circle cx="22" cy="22" r="18" class="hs-meter-fill" pathLength="100" stroke-dasharray="${p??0} 100"/></svg><b>${p==null?'—':Math.round(p)+'%'}</b><small>${title}</small></span>`;
  }
  function poolPlate(p,local=false) {
    const pcent=percent(p.allocation_gb,p.capacity_gb);
    return `<a class="hs-pool ${local?'hs-local':''}" href="#storage" style="--fill:${pcent??0}%" aria-label="${esc((local?'Local storage: ':'Shared storage: ')+(p.display_name||p.name||'Pool')+', '+number(p.allocation_gb)+' of '+number(p.capacity_gb)+' GB used')}"><span class="hs-liquid"></span><b>${esc(p.display_name||p.name||'Storage pool')}</b><span>${local?'Local · ':''}${number(p.allocation_gb)} / ${number(p.capacity_gb)} GB${pcent==null?'':' · '+number(pcent)+'%'}</span></a>`;
  }
  function cluster(m={}) {
    const c=m.cluster||{}, members=c.members||[], ns=nodes(m), witnesses=members.filter(n=>n.role!=='compute'), pools=m.pools||[], shared=pools.filter(p=>p.shared===true), t=m.totals||{};
    const key=id('cluster',m), offline=members.filter(n=>!n.healthy).length, storage=percent(t.used,t.cap);
    const infra=offline||storage>=90?'Poor':storage>=75||m.failedCount?'Fair':'Excellent';
    const sentence=offline?`${offline} node${offline===1?'':'s'} offline`:storage>=90?'Storage capacity needs attention':storage>=75?'Storage capacity getting full':m.failedCount?'Recent tasks need attention':'All systems healthy';
    const fact=(icon,name,value)=>`<div class="hs-fact"><span aria-hidden="true">${icon}</span><div><small>${name}</small><b>${esc(value)}</b></div></div>`;
    let picture=`<div class="hs-tier-heading"><a href="#compute" aria-label="View all virtual machines">Virtual machines</a><span>Workloads run on compute nodes</span></div><div class="hs-node-grid" style="--nodes:${Math.max(1,Math.min(ns.length,4))}">`;
    picture+=ns.map((n,i)=>{
      const vms=sorted(m).filter(v=>v.node===n.name), s=n.healthy?(m.summaries||{})[n.name]:null;
      const locals=pools.filter(p=>!p.shared && (p.node===n.name || p.members?.some(a=>a.node===n.name)));
      return `<article class="hs-node ${n.healthy?'':'hs-offline'}"><a class="hs-vm-chips" href="#compute" aria-label="${esc('Virtual machines on '+label(n)+': '+vms.length)}">${vms.slice(0,6).map(v=>`<span class="hs-mini-vm ${v.state==='running'?'hs-live':'hs-dim'}" title="${esc(v.name)}">${short(v.name,12)}</span>`).join('')||'<span class="hs-empty">No VMs yet</span>'}${vms.length>6?`<span>+${vms.length-6} more</span>`:''}</a><div class="hs-tier-link" aria-hidden="true"></div><a class="hs-node-card" href="#node/${esc(encodeURIComponent(n.name||''))}" aria-label="${esc('Node '+label(n)+', '+(n.healthy?'online':'offline'))}"><span class="hs-node-tier">Nodes</span>${svg(key+'-node-'+i,360,150,'Physical compute node',`<g transform="translate(20 -15) scale(.85)">${server(key+'-node-'+i,10,75,true)}</g>`)}<b class="hs-node-label"><i class="hs-status-dot"></i>${esc(label(n))}</b><span class="hs-node-state">${n.healthy?'Online':'Offline'} · Compute node</span><span class="hs-meters">${ring(s?.cpu_percent,'CPU')}${ring(percent(s?.memory_used_mb,s?.memory_mb),'Memory')}</span></a><div class="hs-tier-link" aria-hidden="true"></div>${locals.map(p=>poolPlate(p,true)).join('')}</article>`;
    }).join('');
    if(!ns.length)picture+='<p class="hs-empty">No compute nodes reported</p>';
    picture+='</div>';
    const totalShared=shared.reduce((a,p)=>a+(finite(p.capacity_gb)?p.capacity_gb:0),0);
    picture+=`<div class="hs-tier-heading"><a href="#storage" aria-label="View cluster storage">Storage</a><span>${shared.length?'One shared storage fabric across compute nodes':'Local storage belongs to its node'}</span></div><div class="hs-shared">${shared.slice(0,3).map(p=>`<div style="flex-grow:${Math.max(.3,totalShared?((finite(p.capacity_gb)?p.capacity_gb:0)/totalShared)*3:1)}">${poolPlate(p)}</div>`).join('')}${shared.length>3?`<a href="#storage" class="hs-pool">+${shared.length-3} more pools</a>`:''}${!pools.length?'<span class="hs-empty">No storage pools reported</span>':''}</div>`;
    return `<section class="home-scenes hs-cluster" aria-label="Cluster at a glance"><header class="hs-cluster-head"><div><span class="hs-eyebrow">Cluster at a glance</span><h2>${esc(c.name||'Standalone server')}</h2><p><span class="hs-health ${c.quorum?'':'hs-unhealthy'}">${c.quorum?(c.ha_capable?'Highly available':'Healthy'):'No quorum'}</span> ${esc(infra+' · '+sentence)}</p></div><a href="#cluster">Manage cluster →</a></header><div class="hs-cluster-picture"><div class="hs-main-tiers">${picture}</div>${witnesses.length?`<aside class="hs-witness"><a href="#cluster" aria-label="${esc(witnesses.map(label).join(', ')+', witness, quorum vote only')}"><svg viewBox="0 0 100 110" aria-hidden="true"><path d="M50 5 85 20v35q-2 28-35 48Q17 83 15 55V20Z" class="hs-shield"/><path d="m33 52 12 12 25-29" class="hs-terminal"/></svg><b>${esc(witnesses.map(label).join(', '))}</b><span>Witness · quorum vote only</span><small>${witnesses.filter(w=>w.healthy).length} / ${witnesses.length} online</small></a><span class="hs-vote">vote</span></aside>`:''}</div><div class="hs-facts">${fact('◇','Deployment',`${ns.length} node${ns.length===1?'':'s'}${witnesses.length?' + '+(witnesses.length>1?witnesses.length+' witnesses':'witness'):''}`)}${fact('◉','Votes online',`${members.filter(n=>n.healthy).length} / ${members.length}`)}${fact('✓','Quorum',c.quorum?'OK':'Lost')}${fact('▦','Processors',t.cpus>0?`${t.sockets>0?t.sockets+' sockets · ':''}${t.cores>0?t.cores+' cores · ':''}${t.cpus} threads`:'—')}${fact('▤','Physical memory',t.mem>0?number(t.mem/1024)+' GB':'—')}${fact('⇄','Live move',c.ha_capable?'VMs can move between nodes while running':'Add a second compute node and a witness for high availability.')}</div></section>`;
  }
  root.HomeScenes={compute,network,cluster};
  if(typeof module!=='undefined')module.exports=root.HomeScenes;
})(globalThis);
