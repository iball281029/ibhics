/* Presentation only: preserve the per-node API mounts used by VM operations. */
(function (root) {
  function pools(rows) {
    const groups = new Map();
    for (const pool of rows) {
      const shared = pool.scope != null ? pool.scope === "shared" : !pool.storage_id && pool.type === "nfs" && !!pool.source;
      const key = pool.storage_id || (shared ? `nfs:${pool.source}` : JSON.stringify([pool.node, pool.name]));
      let group = groups.get(key);
      if (!group) {
        group = { ...pool, shared, members: [] };
        groups.set(key, group);
      } else if (!group.active && pool.active) {
        Object.assign(group, pool);
      }
      group.members.push(pool);
    }
    return [...groups.values()];
  }
  function forNode(rows, node) {
    // Filter attachments before grouping: a different node's mount grants no access.
    return pools(rows.filter(p => p.node === node && p.active));
  }
  function groupFor(rows, node, name) {
    return pools(rows).find(p => p.members.some(m => m.node === node && m.name === name));
  }
  function disks(rows, vms, group) {
    if (!group) return [];
    return vms.flatMap(vm => (vm.disks || []).map((d, i) => ({vm, d, i})))
      .filter(x => group.members.some(m => m.node === x.vm.node && m.name === x.d.pool));
  }
  function isoPools(rows) {
    return pools(rows).filter(p => p.active && ["dir", "disk", "nfs"].includes(p.type));
  }
  function defaultIsoPool(rows) {
    const choices = isoPools(rows), shared = choices.filter(p => p.shared);
    return (shared.length ? shared : choices).sort((a, b) => b.available_gb - a.available_gb)[0];
  }
  function isoBelongs(iso, group) {
    if (!group || !iso.pool) return false;
    if (iso.storage_id && group.storage_id) return iso.storage_id === group.storage_id;
    return group.members.some(m => m.name === iso.pool && (!iso.node || m.node === iso.node));
  }
  root.StorageView = { pools, forNode, groupFor, disks, isoPools, defaultIsoPool, isoBelongs };
  if (typeof module !== "undefined") module.exports = root.StorageView;
})(globalThis);
