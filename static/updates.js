'use strict';
// App updates: checked automatically when the app opens and every 6 hours while it is open.
// A newer release shows a banner with Restart; nothing installs until Restart is pressed.
(() => {
  let state = null, polling = false, lastCheck = 0, followUp = null;
  const CHECK_EVERY = 6 * 60 * 60 * 1000;
  const note = $('update-message');
  const working = () => !!state && ['checking','downloading','restarting'].includes(state.status);
  async function refresh() {
    try {
      const response = await fetch('/api/updates/status', {cache:'no-store'});
      if (!response.ok) return;
      state = await response.json();
      $('app-version').textContent = state.current;
      const available = state.enabled && state.status === 'ready' && !!state.available;
      $('check-updates').disabled = working();
      $('install-update').hidden = !available; $('install-update').disabled = working();
      $('restore-update').disabled = working() || !state.can_restore;
      note.textContent = state.restart_required ? 'Restart the Pi once to turn on automatic updates.' : state.message;
      $('release-notes').textContent = state.available ? `Version ${state.available.version}\n${state.available.notes}` : '';
      // The banner stays until Restart; while printing or preparing it asks you to finish first.
      $('update-banner').hidden = !available && state.status !== 'downloading' && state.status !== 'restarting';
      const blocked = busy || pending();
      $('update-banner-text').textContent = state.status === 'downloading' || state.status === 'restarting' ? 'Updating… the app will restart by itself.'
        : blocked ? 'An update is available. Finish printing or preparing, then restart to apply it.' : 'An update is available. Restart to apply the update.';
      $('update-now').disabled = blocked || working();
      if (working() && !polling && !followUp) followUp = setTimeout(() => { followUp = null; refresh(); }, 1000);
    } catch { note.textContent = 'The app is restarting or unavailable. Reopen Thermal Prep if it does not return.'; }
  }
  function pending() { return !!document.querySelector('#cancel-printer:not([hidden])'); }
  async function autoCheck() {
    if (!state || !state.enabled || working() || Date.now() - lastCheck < CHECK_EVERY) return;
    lastCheck = Date.now();
    try { await api('/api/updates/action', JSON.stringify({action:'check'}), {'Content-Type':'application/json'}); } catch { return; }
    setTimeout(refresh, 1500);
  }
  async function action(kind) {
    if (kind !== 'check' && (busy || pending())) { note.textContent = 'Finish printing or preparing before updating.'; return; }
    // Restarting closes the open document; ask only when there is one.
    const question = kind === 'restore' ? 'Go back to the previous version of the app? It restarts and closes any open document. Your printer settings stay.'
      : 'Restarting closes the document you have open. Your printer settings stay. Restart now?';
    if (kind !== 'check' && (kind === 'restore' || job) && !window.confirm(question)) return;
    try {
      const old = await (await fetch('/health', {cache:'no-store'})).json();
      if (kind !== 'check') { appUpdating = true; setBusy(true); }
      await api('/api/updates/action', JSON.stringify({action:kind}), {'Content-Type':'application/json'});
      if (kind === 'check') { lastCheck = Date.now(); await refresh(); return; }
      polling = true;
      for (const id of ['check-updates','install-update','restore-update','update-now']) $(id).disabled = true;
      $('update-banner').hidden = false; $('update-banner-text').textContent = 'Updating… the app will restart by itself.';
      note.textContent = 'Preparing the update and restarting the app…';
      const deadline = Date.now() + 180000;
      while (Date.now() < deadline) {
        await new Promise(resolve => setTimeout(resolve, 1000));
        try {
          const health = await (await fetch('/health', {cache:'no-store'})).json();
          if (health.instance !== old.instance) { location.reload(); return; }
          const status = await (await fetch('/api/updates/status', {cache:'no-store'})).json();
          note.textContent = status.message; $('update-banner-text').textContent = status.message;
          if (status.status === 'failed') break;
        } catch {} // The process is briefly absent during restart.
      }
      polling = false; appUpdating = false; setBusy(false); await refresh();
    } catch (e) { note.textContent = e.message; $('update-banner-text').textContent = e.message; polling = false; if (appUpdating) { appUpdating = false; setBusy(false); } }
  }
  $('check-updates').addEventListener('click', () => action('check'));
  $('install-update').addEventListener('click', () => action('install'));
  $('update-now').addEventListener('click', () => action('install'));
  $('restore-update').addEventListener('click', () => action('restore'));
  document.addEventListener('preview-state', () => { if (state) refresh(); });
  refresh().then(autoCheck);
  setInterval(() => refresh().then(autoCheck), 60000);
})();
