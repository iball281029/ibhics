/* Pure network policy and label placement helpers; shared by UI and Node checks. */
(function (root) {
  // Guest-reported OS takes precedence over the configured VM profile. Never
  // infer an OS from a VM name (a server called "windows-backup" may run Linux).
  function detectOS(vm = {}, guest = null) {
    const values = [guest?.os_name, vm.guest_info?.os_name, vm.guest?.os_name,
      vm.guest_os?.os_name, vm.guest_os?.name, vm.guest_os, vm.os_type];
    for (const value of values) {
      if (typeof value !== 'string') continue;
      if (/\bwindows\b|^win(?:dows)?(?:server|xp|vista|[0-9])/i.test(value)) return 'windows';
      if (/\blinux\b|ubuntu|debian|centos|fedora|rocky|rhel|red\s*hat|alma(?:linux)?|suse|alpine|amazon linux|oracle linux|arch linux/i.test(value)) return 'linux';
      // A concrete guest report of another OS wins over a stale configured OS.
      if (value.trim() && !/^(unknown|other|n\/a|not reported)$/i.test(value.trim())) return 'other';
    }
    return 'other';
  }
  // Original hologram line art. Only fixed, trusted paths enter the SVG markup.
  const osMarks = {
    windows: '<g fill="ACCENT" stroke="none"><path d="M18 17h12v12H18zM34 17h12v12H34zM18 33h12v12H18zM34 33h12v12H34z"/></g>',
    linux: '<path fill="DARK" d="M21 30c-4 6-7 11-5 15l7-3h18l7 3c2-4-1-9-5-15 2-17-24-17-22 0Z"/><ellipse cx="32" cy="36" rx="10" ry="13" fill="PALE"/><path fill="ACCENT" d="m26 26 6-3 6 3-6 5Zm-3 19-9 5 14 1 2-5m11-1 9 5-14 1-2-5"/><g fill="PALE" stroke="none"><circle cx="27" cy="21" r="3"/><circle cx="37" cy="21" r="3"/></g><g fill="DARK" stroke="none"><circle cx="28" cy="21" r="1.3"/><circle cx="36" cy="21" r="1.3"/></g>',
    other: '<path d="m32 15 15 9v17l-15 9-15-9V24Zm-15 9 15 9 15-9M32 33v17"/>'
  };
  function deviceIcon(kind = 'other', options = {}) {
    const muted = options.stopped, color = muted ? '#8193a5' : ({windows:'#65cfff',linux:'#ffd76e',firewall:'#b49bff'}[kind] || '#3ef0ff');
    const mark = k => osMarks[k].replaceAll('ACCENT', muted ? '#8193a5' : k === 'windows' ? '#65cfff' : '#ffd76e').replaceAll('PALE', muted ? '#9ba7b2' : '#eafaff').replaceAll('DARK','#092335');
    const paths = {
      node: '<rect x="17" y="6" width="30" height="50" rx="3"/><path d="M13 58h38M22 14h14m-14 9h14m-14 9h14m-14 9h14m-14 9h14"/><g fill="'+(muted ? '#8193a5' : '#6dffb3')+'"><circle cx="41" cy="14" r="1.5"/><circle cx="41" cy="23" r="1.5"/><circle cx="41" cy="32" r="1.5"/><circle cx="41" cy="41" r="1.5"/><circle cx="41" cy="50" r="1.5"/></g>',
      switch: '<path d="m6 23 8-9h36l8 9v24H6Zm0 0h52M11 40h4v-9h-4Zm9 0h4v-9h-4Zm9 0h4v-9h-4Zm9 0h4v-9h-4Zm9 0h4v-9h-4"/>',
      internet: '<circle cx="32" cy="30" r="23"/><ellipse cx="32" cy="30" rx="10" ry="23"/><path d="M9 30h46M13 17q19 10 38 0M13 43q19-10 38 0M32 7v46M24 59h16M32 53v6"/>',
      firewall: '<path d="m32 6 22 8-3 22Q46 51 32 58 18 51 13 36l-3-22Z"/><rect x="22" y="29" width="20" height="16" rx="3"/><path d="M26 29v-6a6 6 0 0 1 12 0v6m-6 6v4"/>',
      windows: '<rect x="6" y="7" width="52" height="43" rx="4"/><path d="M25 50v7m14-7v7M18 58h28"/>'+mark('windows'),
      linux: '<rect x="9" y="5" width="46" height="54" rx="4"/><path d="M15 54h8m24 0h2"/>'+mark('linux'),
      other: '<rect x="8" y="7" width="48" height="50" rx="5"/>'+mark('other')
    };
    const content = options.symbolOnly ? mark(osMarks[kind] ? kind : 'other') : (paths[kind] || paths.other);
    return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64" fill="none" stroke="${color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="nw-device-icon" aria-hidden="true">${content}</svg>`;
  }
  function deviceLegend() {
    return '<div class="nw-device-legend" aria-label="Device legend">'+[['node','ibHiCS node'],['switch','Trunk switch'],['internet','Internet / router'],['firewall','Firewall'],['windows','Windows VM'],['linux','Linux VM'],['other','Other VM']].map(([k,label])=>`<span>${deviceIcon(k)}${label}</span>`).join('')+'<span>● Green = running · Gray = stopped</span></div>';
  }
  const ipNumber = (s) => {
    const p = String(s).split('.');
    return p.length === 4 && p.every(x => /^\d{1,3}$/.test(x) && +x <= 255 && String(+x) === x)
      ? p.reduce((a, x) => a * 256 + +x, 0) : null;
  };
  function inCIDR(ip, cidr) {
    const [address, prefix = '32', ...extra] = cidr.split('/'), n = ipNumber(ip), base = ipNumber(address), bits = Number(prefix);
    if (extra.length || n === null || base === null || !/^\d+$/.test(prefix) || bits < 0 || bits > 32) return false;
    const size = 2 ** (32 - bits);
    return Math.floor(n / size) === Math.floor(base / size);
  }
  function ports(text) {
    if (!text) return [];
    if (!/^\d{1,5}(-\d{1,5})?(,\d{1,5}(-\d{1,5})?)*$/.test(text)) throw Error('Use ports such as 80,443,8000-8100');
    return text.split(',').map(part => {
      const [a, b = a] = part.split('-').map(Number);
      if (!(a > 0 && a <= b && b < 65536)) throw Error('Ports must be 1–65535 with ascending ranges');
      return [a, b];
    });
  }
  function endpoint(value, inventory) {
    value = value.trim();
    if (ipNumber(value) !== null) return { label: value, ips: [value], networks: [], vm: null };
    const vm = inventory.find(v => v.name === value.replace(/^vm:/, ''));
    if (!vm) throw Error(`No VM named ${value}`);
    return { label: vm.name, ips: vm.ips || [], networks: (vm.nics || []).map(n => n.network), vm };
  }
  function matches(end, point, members = {}) {
    if (end === 'any') return true;
    if (end.startsWith('vm:')) return point.vm?.name === end.slice(3);
    if (end.startsWith('group:')) return !!point.vm && members[point.vm.uuid] === end.slice(6);
    return point.networks.includes(end) || point.ips.some(ip => inCIDR(ip, end));
  }
  function simulate(rules, flow, inventory, members) {
    const a = endpoint(flow.src, inventory), b = endpoint(flow.dst, inventory);
    for (const [i, r] of rules.entries()) {
      if (r.enabled === false || (r.proto !== 'any' && r.proto !== flow.proto)) continue;
      const ranges = [...ports(r.ports || ''), ...(r.port ? [[r.port, r.port]] : [])];
      if (ranges.length && !(flow.port && ranges.some(([lo, hi]) => +flow.port >= lo && +flow.port <= hi))) continue;
      if (matches(r.src, a, members) && matches(r.dst, b, members)) return { allowed: r.action === 'allow', rule: r.name, index: i + 1, src: a.label, dst: b.label };
    }
    return { allowed: true, rule: '', index: null, src: a.label, dst: b.label };
  }
  const overlaps = (a, b, gap = 5) => a.x < b.x + b.w + gap && a.x + a.w + gap > b.x && a.y < b.y + b.h + gap && a.y + a.h + gap > b.y;
  function placeLabels(points, width, height, obstacles = []) {
    const occupied = [...obstacles], out = [];
    for (const p of points) {
      let box = null;
      // A preferred spot wins whenever it is free.
      const want=p.prefer&&{x:p.prefer.x,y:p.prefer.y,w:p.w,h:p.h};
      if(want&&want.x>=4&&want.y>=4&&want.x+p.w<=width-4&&want.y+p.h<=height-4&&!(p.fixed?out.map(o=>o.box).filter(Boolean):occupied).some(b=>overlaps(want,b,2)))box=want;
      // Search near the front anchor first, then expand in small steps. Sparse
      // six-direction placement left avoidable holes in a 20-VM isometric scene.
      for (let radius = 12; radius <= 240 && !box; radius += 12) {
        for (const dy of [1, -1]) {
          for (const dx of [0, .5, -.5, 1, -1]) {
            const candidate = { x: p.x - p.w / 2 + dx * radius, y: p.y + dy * radius - (dy < 0 ? p.h : 0), w: p.w, h: p.h };
            if (candidate.x < 4 || candidate.y < 4 || candidate.x + p.w > width - 4 || candidate.y + p.h > height - 4 || occupied.some(b => overlaps(candidate, b))) continue;
            box = candidate; break;
          }
          if (box) break;
        }
      }
      if (!box) {
        let nearest = Infinity;
        for (let y = 4; y + p.h <= height - 4; y += 12) {
          for (let x = 4; x + p.w <= width - 4; x += 12) {
            const distance = (x + p.w / 2 - p.x) ** 2 + (y - p.y) ** 2;
            if (distance >= nearest) continue;
            const candidate = {x, y, w: p.w, h: p.h};
            if (occupied.some(b => overlaps(candidate, b))) continue;
            box = candidate; nearest = distance;
          }
        }
      }
      if (box) occupied.push(box);
      out.push({ ...p, box }); // Secondary labels are hidden when no free space remains.
    }
    return out;
  }
  // Networks share one ring around the globe. Each network owns a sector of it;
  // physical nodes stand in the gap at the back. Angle 0 faces the viewer.
  const PITCH = 9.6, ROW = 11.5, ARC = 4.8, GAP = .07;
  function ringPlan(counts) {
    let best=null;
    for (let inner=23; inner<=23+4*60; inner+=4) {
      if (best&&inner+ROW>=best.outer) break;
      for (let rows=1; rows<=12; rows++) {
        const outer=inner+rows*ROW;
        if (best&&outer>=best.outer) break;
        const spans=counts.map(n=>{
          if (!n) return PITCH*.8/inner;
          for (let span=PITCH/inner;;span+=.01) {
            let room=0;for (let r=0;r<rows;r++) room+=Math.floor(span*(inner+r*ROW)/PITCH+1e-6);
            if (room>=n) return span;
          }
        });
        const total=spans.reduce((a,b)=>a+b,0)+GAP*Math.max(0,counts.length-1);
        if (total<=ARC) {best={inner,rows,outer,spans,total};break;}
      }
    }
    return best;
  }
  function dioramaLayout(networks, vms, stopped = true) {
    const members=networks.map(net=>vms.filter(v=>v.nics?.some(n=>n.network===net.name)&&(stopped||v.state==='running')));
    if (!networks.length) return [];
    const plan=ringPlan(members.map(m=>m.length)),spare=Math.min(1.5,(ARC-GAP*(networks.length-1))/plan.spans.reduce((a,b)=>a+b,0));
    const spans=plan.spans.map(s=>s*spare);
    let start=-(spans.reduce((a,b)=>a+b,0)+GAP*(networks.length-1))/2;
    return networks.map((net,i)=>{
      const list=members[i],a0=start,a1=start+spans[i],mid=(a0+a1)/2,r0=plan.inner-5;start=a1+GAP;
      const counts=[];let left=list.length;
      for (let r=0;r<plan.rows&&left>0;r++) {const n=Math.min(left,Math.floor(plan.spans[i]*(plan.inner+r*ROW)/PITCH+1e-6));counts.push(n);left-=n;}
      const r1=plan.inner+(Math.max(1,counts.length)-1)*ROW+5.2,centre=(r0+r1)/2,x=Math.sin(mid)*centre,z=Math.cos(mid)*centre,slots=[];
      counts.forEach((n,r)=>{for (let j=0;j<n;j++) {const v=list[slots.length],a=a0+(a1-a0)*(j+.5)/n,radius=plan.inner+r*ROW;slots.push({uuid:v.uuid,ghost:v.nics[0].network!==net.name,x:Math.sin(a)*radius-x,z:Math.cos(a)*radius-z});}});
      const reach=Math.max(...[a0,mid,a1].flatMap(a=>[r0,r1].map(r=>Math.max(Math.abs(Math.sin(a)*r-x),Math.abs(Math.cos(a)*r-z)))));
      return {x,y:0,z,w:reach*2,d:reach*2,arc:{a0,a1,r0,r1},dense:list.length>12,slots};
    });
  }
  // Physical nodes stand at the back, clear of every network sector.
  function nodeLayout(names, zones = []) {
    const inner=Math.max(34,...zones.filter(z=>z.arc.a1>2.1||z.arc.a0<-2.1).map(z=>z.arc.r1>34?34:0));
    const out=[];let row=0;
    while (out.length<names.length) {
      const radius=inner+row*9,room=Math.max(1,Math.floor(1.2*radius/8.4)),list=names.slice(out.length,out.length+room),step=Math.min(8.8/radius,1.2/list.length);
      list.forEach((name,j)=>{const a=Math.PI-(j-(list.length-1)/2)*step;out.push({name,x:Math.sin(a)*radius,z:Math.cos(a)*radius,y:0,w:7,d:5});});row++;
    }
    return out;
  }
  // Polar position of a world point: angle from the viewer and distance from the globe.
  const polar = (x, z) => ({a: Math.atan2(x, z), r: Math.hypot(x, z)});
  // Saved positions are snapped to free grid cells, so stale or colliding
  // arrangements cannot put two models (and their captions) in one slot.
  function arrangedSlots(zone, positions, network) {
    const free=[...zone.slots];
    return zone.slots.map(slot=>{
      const p=positions?.[slot.uuid+':'+network] || slot;
      let best=0;free.forEach((q,i)=>{if(Math.hypot(q.x-p.x,q.z-p.z)<Math.hypot(free[best].x-p.x,free[best].z-p.z))best=i;});
      return {...slot,x:free[best].x,z:free.splice(best,1)[0].z};
    });
  }
  // Ordered membership only; CSS grid owns all dimensions and containment.
  function topViewLayout(networks, vms, stopped = true) {
    return [...networks].sort((a,b) => (a.name === 'default' ? -1 : b.name === 'default' ? 1 : (a.vlan || 1) - (b.vlan || 1)))
      .map(network => ({ network, cards: vms.filter(vm => (stopped || vm.state === 'running') && vm.nics?.some(n => n.network === network.name))
        .map(vm => ({ vm, ghost: vm.nics[0].network !== network.name })) }));
  }
  function clampSlot(p, zone) {
    const {a0,a1,r0,r1}=zone.arc,at=polar(p.x+zone.x,p.z+zone.z),pad=Math.min((a1-a0)/2,3.6/Math.max(r0,at.r));
    const a=Math.max(a0+pad,Math.min(a1-pad,at.a)),r=Math.max(r0+4,Math.min(r1-4,at.r));
    return Math.abs(a-at.a)<1e-9&&Math.abs(r-at.r)<1e-9?{x:p.x,z:p.z}:{x:Math.sin(a)*r-zone.x,z:Math.cos(a)*r-zone.z};
  }
  function zoneAt(zones, point) {
    if (!Number.isFinite(point.y)) return -1;
    let index = -1, distance = Infinity;
    zones.forEach((z,i) => {
      const dy = Math.abs(point.y - (z.y + .76)), at = polar(point.x, point.z);
      if (dy <= 1 && dy < distance && at.a>=z.arc.a0 && at.a<=z.arc.a1 && at.r>=z.arc.r0 && at.r<=z.arc.r1) {
        index = i; distance = dy;
      }
    });
    return index;
  }
  function stageNicMove(vms, uuid, index, network, networks) {
    const vm=vms.find(v=>v.uuid===uuid);
    if(!vm || !Number.isInteger(index) || !vm.nics[index]) throw Error('Select an existing NIC');
    if(!networks.some(n=>n.name===network)) throw Error('Target network no longer exists');
    return vms.map(v=>v.uuid===uuid?{...v,nics:v.nics.map((n,i)=>i===index?{...n,network}:{...n})}:v);
  }
  function draftRuleFromDrag(vm, target) {
    if(!vm || !target || target === `vm:${vm.name}`) return null;
    return {src:`vm:${vm.name}`,dst:target};
  }
  const api = { nodeLayout, arrangedSlots, topViewLayout, detectOS, deviceIcon, deviceLegend, zoneAt, stageNicMove, draftRuleFromDrag, dioramaLayout, clampSlot, ipNumber, inCIDR, ports, endpoint, matches, simulate, overlaps, placeLabels };
  if (typeof module !== 'undefined') module.exports = api;
  else root.NetworkCore = api;
})(globalThis);
