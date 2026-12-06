/* Cluster File shares. All untrusted text is escaped before HTML rendering. */
(function (root) {
  const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  function connections(share) {
    return {windows: share.smb_address, mac: `smb://${share.address}/${share.name}`,
      linux: share.nfs_address};
  }
  function card(share, usage, manage) {
    const e = escape, limit = share.soft_limit_gb, used = usage?.used_bytes;
    const percent = used != null && limit ? Math.min(100, used / (limit * 1024 ** 3) * 100) : 0;
    const connect = connections(share);
    return `<article class="fs-card"><header><h2>${e(share.name)}</h2><span>${share.protocols.map(e).join(' + ').toUpperCase()}${share.read_only ? ' · Read only' : ''}</span></header>
      <p>${e(share.description)}</p><p class="hint">${e(share.scope === 'virtualstorage' ? 'Cluster · Storage VIP' : `Local · ${share.node}`)}</p>
      ${share.protocols.includes('smb') ? `<div class="fs-address"><code>${e(connect.windows)}</code><button data-fs-copy="${e(connect.windows)}">Copy SMB</button></div><p>Users: ${share.smb_users.map(u => e('ibs-' + u)).join(', ')}</p>` : ''}
      ${share.protocols.includes('nfs') ? `<div class="fs-address"><code>${e(connect.linux)}</code><button data-fs-copy="${e(connect.linux)}">Copy NFS</button></div><p>Networks: ${share.nfs_clients.map(e).join(', ')}</p><p class="hint">Unix group ID: ${e(share.nfs_gid)} · root_squash</p>` : ''}
      <label>Usage: ${used == null ? 'Pending measurement' : `${(used / 1024 ** 3).toFixed(2)} GiB`} / ${limit ? `${e(limit)} GiB soft limit` : 'No soft limit'}</label>
      ${limit ? `<progress max="100" value="${percent}" aria-label="Soft limit usage"></progress>` : ''}
      <p class="hint">${usage?.warning ? `${e(usage.warning)} of soft limit reached · ` : ''}Soft limits do not block writes.</p>
      ${manage ? `<footer><button data-fs-edit="${e(share.name)}">Edit</button><button data-fs-delete="${e(share.name)}">Remove share</button></footer>` : ''}</article>`;
  }
  if (typeof module !== 'undefined') module.exports = {connections, card, escape};
  if (typeof document === 'undefined') return;
  let shares = [], users = [], loading = false, step = 0, editing = null, wizardAddress = null;
  const panel = document.getElementById('storage-panel-shares');
  const dialog = document.getElementById('fileshare-dialog');
  const form = document.getElementById('fileshare-form');
  const userDialog = document.getElementById('share-users-dialog');
  const userForm = document.getElementById('share-user-form');
  const managed = () => canManage('files');
  const error = err => toast(err.message || String(err), true);
  async function render() {
    if (loading) return;
    loading = true;
    try {
      [shares, users] = await Promise.all([api('/shares'), api('/share-users')]);
      document.getElementById('fs-new').hidden = !managed();
      document.getElementById('fs-users').hidden = !managed();
      document.getElementById('fileshares-list').innerHTML = shares.length ? shares.map(s => card(s, null, managed())).join('') : '<p class="hint">No file shares yet. Share a folder through SMB or NFS.</p>';
      document.getElementById('fs-status').textContent = '';
      const usage = await api('/shares/usage');
      document.getElementById('fileshares-list').innerHTML = shares.length ? shares.map(s => card(s, usage.find(u => u.name === s.name), managed())).join('') : '<p class="hint">No file shares yet. Share a folder through SMB or NFS.</p>';
    } catch (err) { document.getElementById('fs-status').textContent = err.message; }
    finally { loading = false; }
  }
  function showStep(next) {
    step = next;
    form.querySelectorAll('[data-fs-step]').forEach((el, i) => { el.hidden = i !== step; el.disabled = i !== step; });
    document.getElementById('fs-step-title').textContent = `${step + 1} / 3 · ${['Name and storage', 'Who can connect', 'Review and connect'][step]}`;
    document.getElementById('fs-back').hidden = step === 0;
    document.getElementById('fs-next').hidden = step === 2;
    document.getElementById('fs-save').hidden = step !== 2;
  }
  function payload() {
    return {name: form.elements.name.value, pool: form.elements.pool.value,
      protocols: ['smb','nfs'].filter(p => form.elements[p].checked),
      smb_users: [...form.querySelectorAll('[name=smb_users]:checked')].map(el => el.value),
      nfs_clients: form.elements.nfs_clients.value.split(/[\s,]+/).filter(Boolean),
      allow_any: form.elements.allow_any.checked, read_only: form.elements.read_only.checked,
      soft_limit_gb: form.elements.soft_limit_gb.value ? Number(form.elements.soft_limit_gb.value) : null,
      description: form.elements.description.value};
  }
  async function wizard(name) {
    try {
      const runtime = await api('/virtual-storage');
      editing = name || null;
      wizardAddress = runtime.created?.spec?.virtual_ip;
      const share = shares.find(s => s.name === name);
      form.reset();
      const nodes = new Set(state.pools.map(p => p.node).filter(Boolean));
      // One cluster, one pool: with more than one node, new shares go on Virtual Storage only.
      const local = state.pools.filter(p => p.active && ['dir','disk'].includes(p.type) && p.scope !== 'shared'
        && (nodes.size <= 1 || (share && share.pool === `${p.node}:${p.name}`)));
      form.elements.pool.innerHTML = (runtime.created ? '<option value="virtualstorage">Virtual Storage · cluster</option>' : '') + local.map(p => `<option value="${escape(`${p.node}:${p.name}`)}">${escape(p.display_name || p.name)} · ${escape(p.node)}</option>`).join('')
        || '<option value="" disabled selected>Set up Virtual Storage first (Storage > Virtual Storage)</option>';
      document.getElementById('fs-user-options').innerHTML = [...new Set(users.map(u => u.name))].map(u => `<label class="inline"><input type="checkbox" name="smb_users" value="${escape(u)}"> ${escape(u)}</label>`).join('') || '<p>Create a Share user before enabling SMB.</p>';
      form.elements.name.value = share?.name || '';
      form.elements.name.readOnly = !!share;
      form.elements.pool.value = share?.pool || form.elements.pool.value;
      form.elements.pool.disabled = !!share;
      form.elements.smb.checked = share ? share.protocols.includes('smb') : true;
      form.elements.nfs.checked = share ? share.protocols.includes('nfs') : false;
      form.elements.nfs_clients.value = share?.nfs_clients.join('\n') || '';
      form.elements.soft_limit_gb.value = share?.soft_limit_gb || '';
      form.elements.description.value = share?.description || '';
      form.elements.read_only.checked = share?.read_only || false;
      form.elements.allow_any.checked = share?.allow_any || false;
      form.elements.allow_any.closest('label').hidden = !isAdmin();
      form.querySelectorAll('[name=smb_users]').forEach(el => { el.checked = !!share?.smb_users.includes(el.value); });
      document.getElementById('fs-wizard-error').textContent = '';
      showStep(0); dialog.showModal();
    } catch (err) { error(err); }
  }
  document.getElementById('fs-next').onclick = () => {
    const valid = [...form.querySelector(`[data-fs-step="${step}"]`).querySelectorAll('input,select,textarea')].every(el => el.reportValidity());
    if (!valid) return;
    const data = payload();
    if (step === 1 && (!data.protocols.length || (data.protocols.includes('smb') && !data.smb_users.length) || (data.protocols.includes('nfs') && !data.nfs_clients.length))) {
      document.getElementById('fs-wizard-error').textContent = 'Choose a protocol and its allowed users or networks.'; return;
    }
    document.getElementById('fs-wizard-error').textContent = '';
    if (step === 1) {
      const current = shares.find(s => s.name === editing);
      const address = current?.address || (data.pool === 'virtualstorage' ? wizardAddress : '<node IP>');
      document.getElementById('fs-review').textContent = `${data.name} · ${data.pool} · ${data.protocols.join(' + ')}\n${data.read_only ? 'Read only' : 'Read and write'} · ${data.soft_limit_gb || 'No'} GiB soft limit\nSMB login: ${data.smb_users.map(u => 'ibs-' + u).join(', ')}\nNFS clients: ${data.nfs_clients.join(', ')}\nWindows: \\\\${address}\\${data.name}\nMac: smb://${address}/${data.name}\nLinux: mount -t nfs ${address}:${current?.path || '<storage root>/.ibhics-shares/' + data.name} /mnt/share\nNFS requires the numeric Unix group ID shown after creation.`;
    }
    showStep(step + 1);
  };
  document.getElementById('fs-back').onclick = () => showStep(step - 1);
  form.onsubmit = async event => {
    event.preventDefault();
    const save = document.getElementById('fs-save'); save.disabled = true;
    try {
      const data = payload();
      if (editing) { delete data.name; delete data.pool; await patch(`/shares/${enc(editing)}`, data); }
      else await post('/shares', data);
      dialog.close(); await render();
    } catch (err) { document.getElementById('fs-wizard-error').textContent = err.message; }
    finally { save.disabled = false; }
  };
  document.querySelectorAll('[data-fs-close]').forEach(button => { button.onclick = () => button.closest('dialog').close(); });
  document.getElementById('fs-new').onclick = () => wizard();
  function userList() {
    document.getElementById('fs-users-list').innerHTML = [...new Set(users.map(u => u.name))].map(u => `<div class="fs-address"><b>${escape(u)} <small>Login: ibs-${escape(u)}</small></b><button data-user-password="${escape(u)}">Change password</button><button data-user-delete="${escape(u)}">Remove</button></div>`).join('') || '<p>No share users.</p>';
  }
  document.getElementById('fs-users').onclick = () => { userForm.reset(); userForm.elements.name.readOnly = false; userList(); userDialog.showModal(); };
  userForm.onsubmit = async event => {
    event.preventDefault();
    const name = userForm.elements.name.value, password = userForm.elements.password.value;
    const button = userForm.querySelector('[type=submit]'); button.disabled = true;
    try {
      if (userForm.elements.name.readOnly) await post(`/share-users/${enc(name)}/password`, {password});
      else await post('/share-users', {name, password});
      userForm.reset(); userForm.elements.name.readOnly = false;
      await render(); userList();
    } catch (err) { error(err); }
    finally { userForm.elements.password.value = ''; button.disabled = false; }
  };
  userDialog.addEventListener('close', () => { userForm.elements.password.value = ''; });
  userDialog.onclick = async event => {
    const change = event.target.closest('[data-user-password]'), remove = event.target.closest('[data-user-delete]');
    if (change) { userForm.elements.name.value = change.dataset.userPassword; userForm.elements.name.readOnly = true; userForm.elements.password.focus(); }
    if (remove && confirm(`Remove share user ${remove.dataset.userDelete}?`)) {
      try { await del(`/share-users/${enc(remove.dataset.userDelete)}`); await render(); userList(); } catch (err) { error(err); }
    }
  };
  panel.onclick = async event => {
    const copy = event.target.closest('[data-fs-copy]'), edit = event.target.closest('[data-fs-edit]'), remove = event.target.closest('[data-fs-delete]');
    try {
      if (copy) { await navigator.clipboard.writeText(copy.dataset.fsCopy); toast('Connection address copied'); }
      if (edit) await wizard(edit.dataset.fsEdit);
      if (remove && confirm(`Remove share ${remove.dataset.fsDelete}? Its files will be kept.`)) { await del(`/shares/${enc(remove.dataset.fsDelete)}`); await render(); }
    } catch (err) { error(err); }
  };
  root.FileSharesUI = {render};
})(typeof window === 'undefined' ? globalThis : window);
