/* One navigation list shared by the desktop sidebar and the mobile drawer. */
window.MainNavigation = (() => {
  const sidebar = document.getElementById('main-sidebar');
  const menu = document.getElementById('menu');
  const opener = document.getElementById('navigation-open');
  const closer = document.getElementById('navigation-close');
  const collapse = document.getElementById('navigation-collapse');
  const scrim = document.getElementById('navigation-scrim');
  const phone = matchMedia('(max-width: 700px)');
  const desktop = matchMedia('(min-width: 1200px)');
  const key = 'ibhics-navigation-compact-v1';
  let preference = null, opened = false, returnFocus, savedOverflow = '';
  try { preference = localStorage.getItem(key); } catch { /* storage unavailable */ }
  function layout() {
    const compact = !phone.matches && (preference === null ? !desktop.matches : preference === 'true');
    document.body.classList.toggle('navigation-compact', compact);
    sidebar.hidden = phone.matches && !opened;
    collapse.setAttribute('aria-expanded', String(!compact));
    const action = compact ? 'Expand menu' : 'Collapse menu';
    collapse.setAttribute('aria-label', action);
    collapse.title = action;
  }
  function close() {
    if (!opened) return;
    opened = false;
    scrim.hidden = true;
    opener.setAttribute('aria-expanded', 'false');
    sidebar.removeAttribute('role');
    sidebar.removeAttribute('aria-modal');
    document.querySelector('.shell').inert = false;
    document.querySelector('.ai-launcher')?.removeAttribute('inert');
    document.querySelector('.ai-panel')?.removeAttribute('inert');
    document.body.style.overflow = savedOverflow;
    document.body.classList.remove('navigation-open');
    layout();
    returnFocus?.focus();
  }
  function open() {
    if (!phone.matches || opened) return;
    returnFocus = document.activeElement;
    opened = true;
    savedOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    document.body.classList.add('navigation-open');
    sidebar.setAttribute('role', 'dialog');
    sidebar.setAttribute('aria-modal', 'true');
    document.querySelector('.shell').inert = true;
    document.querySelector('.ai-launcher')?.setAttribute('inert', '');
    document.querySelector('.ai-panel')?.setAttribute('inert', '');
    scrim.hidden = false;
    opener.setAttribute('aria-expanded', 'true');
    layout();
    closer.focus();
  }
  opener.addEventListener('click', open);
  closer.addEventListener('click', close);
  scrim.addEventListener('click', close);
  menu.addEventListener('click', event => { if (event.target.closest('a')) close(); });
  collapse.addEventListener('click', () => {
    hideTip();
    preference = String(!document.body.classList.contains('navigation-compact'));
    try { localStorage.setItem(key, preference); } catch { /* storage unavailable */ }
    layout();
  });
  document.addEventListener('keydown', event => {
    if (!opened) return;
    if (event.key === 'Escape') { event.preventDefault(); close(); }
    if (event.key === 'Tab') {
      const focusable = [...sidebar.querySelectorAll('a[href], button')].filter(el => el.getClientRects().length && !el.disabled);
      const first = focusable[0], last = focusable.at(-1);
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }
  });
  phone.addEventListener('change', () => { close(); layout(); });
  desktop.addEventListener('change', layout);
  // Icons only: name the pointed or focused item beside the sidebar.
  const tip = document.getElementById('navigation-tip');
  function showTip(event) {
    const link = event.target.closest?.('a[data-page]');
    if (!link || !document.body.classList.contains('navigation-compact')) { tip.hidden = true; return; }
    tip.textContent = link.querySelector('.nav-label').textContent;
    tip.hidden = false;
    const box = link.getBoundingClientRect();
    tip.style.top = `${box.top + box.height / 2}px`;
  }
  const hideTip = () => { tip.hidden = true; };
  menu.addEventListener('pointerover', showTip);
  menu.addEventListener('focusin', showTip);
  menu.addEventListener('pointerleave', hideTip);
  menu.addEventListener('focusout', hideTip);
  menu.addEventListener('scroll', hideTip, {passive:true});
  function activate(page) {
    const section = {vm:'compute', node:'cluster', recycle:'compute', fabric:'home'}[page] || page;
    menu.querySelectorAll('a[data-page]').forEach(link => {
      const active = link.dataset.page === section;
      link.classList.toggle('active', active);
      if (active) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    });
  }
  function health(cluster) {
    const line = document.getElementById('navigation-health');
    line.hidden = typeof cluster?.quorum !== 'boolean';
    line.textContent = line.hidden ? '' : cluster.quorum ? '● Cluster quorum OK' : '● Cluster quorum lost';
    line.classList.toggle('bad', cluster?.quorum === false);
    line.title = line.textContent;
  }
  layout();
  return {open, close, activate, health};
})();
