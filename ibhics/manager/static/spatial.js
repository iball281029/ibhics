/* Data-backed spatial presentation. Existing app.js owns all management actions. */
window.SpatialUI = (() => {
  // The VM page shows only the cards and list; summary figures sit above them.
  function renderVMs() {
    const all = state.vms, running = all.filter(v => v.state === 'running');
    const measuredCPU = running.map(v => state.stats[v.uuid]?.cpu_pct).filter(Number.isFinite);
    const measuredMemory = running.map(v => state.stats[v.uuid]?.mem_used_mb).filter(Number.isFinite);
    const cpu = measuredCPU.length ? measuredCPU.reduce((a,b) => a+b,0) / measuredCPU.length : null;
    const memory = measuredMemory.reduce((a,b) => a+b,0);
    const rx = running.reduce((s,v) => s + (state.stats[v.uuid]?.net_rx_bps || 0), 0);
    const hasNetwork = running.some(v => Number.isFinite(state.stats[v.uuid]?.net_rx_bps) || Number.isFinite(state.stats[v.uuid]?.net_tx_bps));
    const tx = running.reduce((s,v) => s + (state.stats[v.uuid]?.net_tx_bps || 0), 0);
    const kpi = (label,value,note,cls,mini = "") => `<div class="spatial-kpi ${cls}"><span>${esc(label)}</span><strong>${value}</strong><p>${esc(note)}</p>${mini ? `<div class="vx-mini">${mini}</div>` : ""}</div>`;
    const tube = p => `<span class="vx-meter"><i style="width:${Math.max(0,Math.min(100,p))}%"></i></span>`;
    const dots = all.length && all.length <= 48 ? `<span class="vx-dots">${all.map(v => `<i class="${v.state === 'running' ? '' : 'off'}"></i>`).join('')}</span>` : '';
    // Aggregate matching sample times from the existing, real VM history only.
    const samples = new Map();
    for (const vm of running) for (const point of vxHistory[vm.uuid] || []) {
      if (!Number.isFinite(point.net)) continue;
      samples.set(point.at, (samples.get(point.at) || 0) + point.net);
    }
    const trail = [...samples].sort((a,b) => a[0]-b[0]).slice(-40);
    const peak = Math.max(1,...trail.map(p => p[1]));
    const spark = trail.length < 2 ? '' : `<svg viewBox="0 0 70 28" aria-hidden="true"><polyline points="${trail.map((p,i) => `${i*70/(trail.length-1)},${26-p[1]/peak*24}`).join(' ')}"/></svg>`;
    const allocated = running.reduce((sum,v) => sum+v.memory_mb,0);
    document.getElementById('spatial-vm-kpis').innerHTML = [
      kpi('ONLINE WORKLOADS', `${running.length}<small> / ${all.length}</small>`, `${all.length-running.length} not running`, 'k-green', dots),
      kpi('VM CPU AVERAGE', cpu == null ? '—' : `${cpu.toFixed(1)}<small> %</small>`, `${measuredCPU.length} of ${running.length} running VMs reporting`, 'k-cyan', cpu == null ? '' : tube(cpu)),
      kpi('VM MEMORY IN USE', measuredMemory.length ? gbText(memory) : '—', `${measuredMemory.length} of ${running.length} running VMs reporting`, 'k-pink', measuredMemory.length && allocated ? tube(memory/allocated*100) : ''),
      kpi('VM NETWORK', hasNetwork ? `${rate(rx)}` : '—', hasNetwork ? `received · ${tx ? `${size(tx)}/s` : '0'} sent` : 'No network metrics reported', 'k-violet', spark),
    ].join('');
  }

  function storage(data) {
    const box = document.getElementById('virtual-storage-status');
    box.querySelector('.spatial-fabric')?.remove();
    const computes = data.nodes.filter(n => n.role === 'compute');
    const witness = data.nodes.find(n => n.role === 'witness');
    const entries = computes.map((node,index) => ({node,x:computes.length===1?50:20+60*index/Math.max(1,computes.length-1),y:68}));
    if (witness) entries.push({node:witness,x:50,y:27});
    const lines = entries.filter(e => e.node.role !== 'witness').map(e => `<path d="M50 48L${e.x} ${e.y}"/>`).join('') + (witness ? '<path d="M50 27V48"/>' : '');
    const graph = document.createElement('div'); graph.className = 'spatial-fabric';
    graph.innerHTML = `<div class="spatial-fabric-grid" aria-hidden="true"></div><div class="spatial-fabric-caption">REPLICATION / STORAGE TOPOLOGY</div><svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true"><g stroke="#a8bcd4" stroke-width=".35" fill="none">${lines}</g><circle cx="50" cy="48" r="1.8" fill="#b3a5dc"/></svg>` + entries.map(({node,x,y}) => {
      const resource = node.resources?.find(r => r.name === data.created?.spec.name);
      const disks = resource?.devices || [];
      const upToDate = disks.length && disks.every(d => d['disk-state'] === 'UpToDate' && d.quorum);
      const status = !node.healthy ? 'Offline' : node.role==='witness' ? 'Quorum witness' : resource ? upToDate ? 'Up to date' : 'Check synchronization' : node.software_ready ? 'Software ready' : 'Preparation required';
      return `<div class="spatial-fabric-node ${node.role==='witness'?'witness':''}" style="left:${x}%;top:${y}%"><strong>${esc(node.display_name || node.name)}</strong><small>${node.role==='witness'?'Arbiter · no VM data':'Data node'}</small><span class="badge ${node.healthy?'plain':'failed'}">${esc(status)}</span></div>`;
    }).join('') + `<div class="spatial-fabric-foot">${witness ? 'Arbiter votes in quorum and stores no VM data.' : 'No Arbiter connected.'} ${data.created ? 'Configured capacity: '+esc(String(data.created.spec.size_gib))+' GiB.' : 'Virtual Storage has not been created.'}</div>`;
    box.prepend(graph);
  }
  return {renderVMs,storage};
})();

/* Home scene: links use the existing hash router; all geometry is decorative. */
(() => {
  const hero = document.querySelector('.nexus-hero');
  const visual = hero?.querySelector('.nexus-visual');
  if (!visual) return;
  const button = visual.querySelector('.nexus-motion');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  let paused = reduced.matches;
  const sync = () => {
    visual.classList.toggle('is-paused', paused);
    button.disabled = reduced.matches;
    button.setAttribute('aria-pressed', String(paused));
    button.setAttribute('aria-label', paused ? 'Resume infrastructure animation' : 'Pause infrastructure animation');
    button.textContent = paused ? '▶' : 'Ⅱ';
  };
  button.addEventListener('click', () => { paused = !paused; sync(); });
  reduced.addEventListener('change', () => { paused = reduced.matches; sync(); });
  visual.addEventListener('pointermove', event => {
    if (paused || reduced.matches || event.pointerType !== 'mouse') return;
    const rect = visual.getBoundingClientRect();
    visual.style.setProperty('--tilt-x', `${(0.5 - (event.clientY - rect.top) / rect.height) * 9}deg`);
    visual.style.setProperty('--tilt-y', `${((event.clientX - rect.left) / rect.width - 0.5) * 12}deg`);
  }, {passive:true});
  visual.addEventListener('pointerleave', () => {
    visual.style.setProperty('--tilt-x', '0deg');
    visual.style.setProperty('--tilt-y', '0deg');
  });
  const visibility = new IntersectionObserver(entries => {
    hero.classList.toggle('is-offscreen', !entries[0].isIntersecting || document.hidden);
  });
  visibility.observe(hero);
  document.addEventListener('visibilitychange', () => {
    hero.classList.toggle('is-offscreen', document.hidden || hero.getBoundingClientRect().bottom < 0);
  });
  sync();
})();

// Observe the stable mount, so data refreshes do not need a new observer.
(() => {
  const panel = document.getElementById('home-cluster-scene');
  if (!panel) return;
  let visible = false;
  const sync = () => panel.classList.toggle('is-offscreen', !visible || document.hidden);
  const observer = new IntersectionObserver(entries => { visible = entries[0].isIntersecting; sync(); });
  observer.observe(panel);
  document.addEventListener('visibilitychange', sync);
})();
