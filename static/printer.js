'use strict';
// Printing is always an explicit click. Polling only reads status. The server enforces every rule:
// Print needs confirmed:true (and an acknowledgement when the page has quality warnings); after a print
// the paper must be confirmed before the next one; nothing is ever resent automatically.
(() => {
  let state = null, initialised = false, pending = false, reachable = false, questionId = null, timer = null, notice = '';
  // After "Back" on a recorded answer, show the answer buttons again until a new one is chosen.
  let choosingAgain = false, shownFailure = null;
  const operationButtons = ['scan-printers','refresh-printer','pair-printer','connect-printer','disconnect-printer','print-test','check-page','check-test'];
  const config = () => ({address:$('printer-address').value.trim().toUpperCase(), channel:Number($('printer-channel').value), media:mediaValue(),
    density:Number($('printer-density').value), print_mode:Number($('printer-mode').value), chunk_size:Number($('printer-chunk').value), pause_ms:Number($('printer-pause').value)});
  const post = (path, data) => api('/api/printer/' + path, JSON.stringify(data), {'Content-Type':'application/json'});
  const requestId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
  const showError = text => { $('error').textContent = text; $('error').hidden = !text; };

  // Server messages in plain words. Anything not listed is shown as the server wrote it.
  const PLAIN = [
    [/^Starting…$/, 'Starting…'],
    [/^(Connecting to the Rongta F11 for this page…|Opening a Bluetooth serial connection…)$/, 'Connecting to the printer…'],
    [/^Sending printer data over Bluetooth\./, 'Sending to printer…'],
    [/^F11 connected\./, 'Printer connected.'],
    [/^Printer setup refreshed\.$/, ''],
    [/^Scan complete\./, 'Search finished. Choose your printer.'],
    [/^Printer paired and remembered\./, 'Printer paired.'],
    [/^Printer connection closed\./, 'Printer disconnected.'],
    [/^Data sent\. Check the paper/, ''],
    [/^Checks passed:/, 'Check passed: the printer and this page are ready. Nothing was printed.'],
  ];
  function plain(text) {
    if (!text) return '';
    for (const [pattern, words] of PLAIN) if (pattern.test(text)) return words;
    return text.replace(/ No automatic retry or mid-page resume\..*$/, '').replace(/power-cycle the F11/g, 'turn the F11 off and on');
  }
  function running() { return appUpdating || pending || !!(state && state.task && state.task.status === 'running'); }
  function printTask() { return state && state.task && ['print','test'].includes(state.task.kind) ? state.task : null; }

  function printerLabel() {
    if (!reachable) return 'Unavailable';
    if (state.task && state.task.status === 'running' && ['setup','connect','pair'].includes(state.task.kind)) return 'Connecting…';
    if (state.task && state.task.status === 'running' && state.task.kind === 'scan') return 'Searching…';
    if (!state.driver.ready) return 'Needs setup';
    if (state.connection.connected) return 'Connected';
    const device = state.discovery.devices.find(d => d.address.toUpperCase() === config().address);
    if (device && !device.paired) return 'Not paired';
    return config().address ? 'Ready' : 'Choose';
  }

  // After printing: Printing… (the server is still waiting for the page to come out) → How did it come out?
  const AFTER = {
    printing: () => ({title:'Printing…', text:'Keep the paper path clear.'}),
    check: () => ({title:'How did it come out?', text:state.task && state.task.status === 'failed' ? 'Printing stopped early.' : ''}),
    stuck: () => ({title:'Free the sheet', text:'Press the F11 feed button. Still stuck? Turn the printer off and on, then pull the sheet out gently.', button:'Paper is clear'}),
    blank: () => ({title:'Turn the paper over', text:loose() ? 'Only the shiny side prints. Put the sheet in the other way round.' : 'Only the shiny side prints. Load the pack the other way round.', button:'Paper is turned over'}),
    distorted: () => ({title:'Printed squashed', text:pdfActual() ? 'Keep this sheet. Measure the scales printed beside the drawing and enter them under Check the printed size, then save a problem report (Help) before trying again.' : 'Very detailed pages can print squashed: make the page lighter or clean up the background. If prints always come out smaller, use Help → Correct the print size.', button:'Ready to try again'}),
    'no-response': () => ({title:'Nothing printed', text:'Check the printer is on and the paper is in, then try again.', button:'Ready to try again'}),
    visible: () => ({title:loose() ? 'Next sheet' : 'Next page', text:loose() ? 'Shiny side to the print head.' : 'Tear the page off at the fold.', button:'Ready'}),
    recovery: () => ({title:'Check the paper', text:'The last print may not have finished. Let it stop, take out the sheet and load a fresh one.', button:'Paper is ready'}),
  };
  function afterPhase() {
    const task = printTask();
    if (task && task.status === 'running' && task.total && task.sent >= task.total) return 'printing';
    if (!state.paper_check || (state.task && state.task.status === 'running')) return '';
    const last = state.last_print;
    if (!last || last.task_id !== state.paper_check.task_id) return 'recovery';
    if (choosingAgain || last.outcome === 'unconfirmed') return 'check';
    return last.outcome;
  }
  function renderAfter() {
    const phase = reachable ? afterPhase() : '';
    $('recovery').hidden = !phase; document.body.classList.toggle('answering', ['printing','check'].includes(phase));
    if (!phase) return phase;
    const copy = AFTER[phase]();
    $('outcome-title').textContent = copy.title; $('outcome-text').textContent = copy.text; $('outcome-text').hidden = !copy.text;
    $('printing-progress').hidden = phase !== 'printing';
    const choosing = ['printing','check'].includes(phase);
    $('outcome-choices').hidden = !choosing; $('outcome-next').hidden = choosing;
    $('outcome-back').hidden = phase === 'recovery';
    // The server records an answer only once the print has finished, so the buttons wait for that.
    for (const button of document.querySelectorAll('[data-outcome]')) button.disabled = pending || phase === 'printing';
    if (!choosing) { $('paper-label').textContent = copy.button; $('paper-ready').disabled = running(); }
    return phase;
  }

  // After an Actual-size print: measure the printed scales. Recorded with that print; never changes settings.
  const NAMES = {along:'Along the paper', across:'Across'};
  function measured(rec) {
    const last = rec.measurements && rec.measurements[rec.measurements.length - 1];
    if (!last) return null;
    const parts = Object.entries(last.results).map(([axis, r]) => {
      const off = r.difference_mm;
      return `${NAMES[axis]}: ${r.measured_mm} mm, ` + (r.within_tolerance ? `correct (within ${last.tolerance_mm} mm).`
        : `${Math.abs(off).toFixed(1)} mm ${off < 0 ? 'short' : 'long'} (${r.percent}% of ${r.commanded_mm} mm).`);
    });
    const ok = Object.values(last.results).every(r => r.within_tolerance);
    return {ok, text:parts.join(' ') + (ok ? '' : ' This is saved with this print in the problem report. Nothing has been changed.')};
  }
  function renderMeasure(phase) {
    const rec = state && state.last_record, scales = rec && rec.page && rec.page.scales;
    const show = !!(reachable && rec && rec.kind === 'print' && rec.status === 'sent' && scales && Object.keys(scales).length
      && !['printing','check'].includes(phase) && !(state.task && state.task.status === 'running')
      && localStorage.getItem('thermalprep.measureDone') !== rec.id);
    $('measure').hidden = !show;
    if (!show) return;
    for (const axis of ['along','across']) $(`measured-${axis}-label`).hidden = !scales[axis];
    const expected = Object.entries(scales).map(([axis, v]) => `${v.mm} mm ${axis === 'along' ? 'along the paper' : 'across'}`).join(' and ');
    $('measure-text').textContent = `Measure each scale from its first long tick to its last. They should be ${expected}.`;
    const verdict = measured(rec);
    $('measure-result').textContent = verdict ? verdict.text : '';
    $('measure-result').classList.toggle('off', !!verdict && !verdict.ok);
    $('measure-save').disabled = pending;
  }

  function render() {
    const active = running();
    const selected = config();
    documentControls();
    $('printer-chip-label').textContent = state ? printerLabel() : 'Checking…';
    $('printer-open').classList.toggle('on', reachable && !!state && state.connection.connected);
    $('printer-open').setAttribute('aria-label', `Printer: ${$('printer-chip-label').textContent}. The app connects for each print. Change printer`);
    for (const id of operationButtons) $(id).disabled = active || !reachable;
    // Settings lock only while the printer is working (not while a setting is being saved), so focus stays put.
    const taskRunning = appUpdating || !!(state && state.task && state.task.status === 'running');
    for (const id of ['printer-address','printer-density','printer-device']) $(id).disabled = taskRunning;
    document.querySelectorAll('input[name=media]').forEach(el => el.disabled = taskRunning);
    const phase = state ? renderAfter() : '';
    renderMeasure(phase);
    const ready = reachable && state && state.driver.ready;
    const task = state && state.task;
    // Transfer and status
    const sending = task && task.status === 'running' && ['print','test'].includes(task.kind) && task.total && task.sent < task.total;
    $('transfer-progress').hidden = !sending; $('cancel-printer').hidden = !(task && task.status === 'running'); $('cancel-printer').disabled = pending;
    if (sending) { $('transfer-progress').max = task.total; $('transfer-progress').value = task.sent; }
    if (!busy) {
      let text = notice;
      if (!text && task && task.status === 'running') text = sending ? `Sending to printer · ${Math.round(100 * task.sent / task.total)}%` : phase === 'printing' ? '' : plain(task.message);
      else if (!text && task && ['done','sent','cancelled'].includes(task.status)) text = plain(task.message);
      if (text || (task && task.status === 'running')) message(text);
    }
    // A failed task's message is shown once; it is not brought back after the next action clears it.
    if (reachable && task && task.status === 'failed' && !pending && task.id !== shownFailure) { shownFailure = task.id; showError(plain(task.message)); }
    // Print
    const pageWarnings = result ? result.warnings : [];
    const blank = !!result && !result.black_pixels;
    const canPrint = ready && job && result && !dirty && !busy && !blank && !active && !state.paper_check;
    $('print-bar').hidden = !(job && result && !dirty && !(state && state.paper_check) && !(task && task.status === 'running' && ['print','test'].includes(task.kind)));
    const pages = job ? job.pages : 1, page = result ? result.settings.page : 1;
    $('print-label').textContent = !reachable ? 'Waiting for the app…' : state && !state.driver.ready ? 'Set up printer' : pages > 1 ? `Print page ${page} of ${pages}` : 'Print';
    $('print-page').dataset.does = state && reachable && !state.driver.ready ? 'setup' : 'print';
    $('print-page').disabled = $('print-page').dataset.does === 'setup' ? active : !canPrint;
    const reason = blank ? 'This page is blank. Choose another page or make it darker.' : reachable && state && !state.driver.ready ? state.driver.message : '';
    $('print-requirements').textContent = reason; $('print-requirements').hidden = !reason;
    $('print-guide').hidden = $('print-bar').hidden || blank;
    const warnings = [state && state.config_warning, ...pageWarnings].filter(Boolean);
    $('warnings').replaceChildren(...warnings.map(text => Object.assign(document.createElement('p'), {textContent:text})));
    $('warnings').hidden = !warnings.length || $('print-guide').hidden;
    // A very detailed (dense) page has printed squashed: say so plainly and offer the fix.
    const heavy = !!result && result.settings.mode === 'dither' && result.coverage > 15;
    $('heavy-note').hidden = !heavy || $('print-guide').hidden;
    $('heavy-clean').hidden = Number($('tone').value) <= -3 && $('clean_background').checked;
    if (!state) return;
    // Printer panel
    $('driver-status').textContent = state.driver.ready ? '' : state.driver.message; $('driver-status').hidden = state.driver.ready;
    const device = state.discovery.devices.find(d => d.address.toUpperCase() === selected.address);
    $('paired-status').textContent = device ? `${device.name}: ${device.paired ? 'paired' : 'not paired yet'}.` : selected.address ? 'Your saved F11. It connects when you print.' : 'Choose your printer.';
    $('connect-printer').lastChild.textContent = state.connection.connected && state.connection.address === selected.address ? 'Connected' : 'Connect';
    $('connect-printer').disabled = active || !reachable || (state.connection.connected && state.connection.address === selected.address);
    $('disconnect-printer').disabled = active || !state.connection.connected;
    const checked = state.readiness;
    $('readiness-message').textContent = checked ? `Check passed. Nothing was printed. This page is ${checked.bytes.toLocaleString()} bytes; allow about ${Math.ceil(checked.minimum_seconds)} seconds to send.` : 'Runs the real driver and opens Bluetooth, but sends nothing to print and feeds no paper.';
    $('check-page').disabled = active || !!state.paper_check || !ready || !job || !result || dirty || busy || blank;
    $('check-test').disabled = active || !!state.paper_check || !ready;
    $('print-test').disabled = active || !ready || !!state.paper_check;
    // Pairing questions open the printer panel so they are never missed.
    const q = state.prompt;
    $('pairing-question').hidden = !q;
    if (q) {
      if (!$('printer-panel').open) openPanel('printer-panel');
      if (q.id !== questionId) { $('pairing-value').value = ''; questionId = q.id; }
      $('pairing-message').textContent = q.message;
      $('pairing-value').hidden = q.kind === 'confirm';
      $('pairing-value').maxLength = q.kind === 'passkey' ? 6 : 16; $('pairing-value').inputMode = q.kind === 'passkey' ? 'numeric' : 'text';
      $('pairing-submit').textContent = q.kind === 'confirm' ? 'Confirm code' : q.kind === 'passkey' ? 'Submit passkey' : 'Submit PIN';
    } else { questionId = null; $('pairing-value').value = ''; }
    $('pairing-submit').disabled = pending; $('pairing-reject').disabled = pending;
  }

  async function refresh() {
    clearTimeout(timer);
    try {
      const response = await fetch('/api/printer/status', {cache:'no-store'});
      if (!response.ok) throw new Error('Printer status could not be read. Reload the app.');
      state = await response.json(); reachable = true;
      if (!initialised) {
        $('printer-address').value = state.config.address; $('printer-channel').value = state.config.channel; $('printer-density').value = state.config.density;
        $('printer-mode').value = state.config.print_mode; $('printer-chunk').value = state.config.chunk_size; $('printer-pause').value = state.config.pause_ms;
        setMedia(state.config.media); initialised = true;
      }
      const select = $('printer-device'), signature = JSON.stringify(state.discovery.devices);
      if (select.dataset.signature !== signature) {
        const previous = select.value;
        select.replaceChildren(new Option('Your saved F11', ''));
        for (const device of state.discovery.devices) select.add(new Option(`${device.name}${device.paired ? ' · paired' : ''}`, device.address));
        select.value = previous; select.dataset.signature = signature;
      }
    } catch (e) { reachable = false; showError(e.message + ' Nothing is ever resent automatically.'); }
    render(); timer = setTimeout(refresh, state && state.task && state.task.status === 'running' ? 800 : 3000);
  }
  async function exclusive(work) {
    if (pending) return;
    pending = true; notice = ''; showError(''); render();
    try { await work(); }
    catch (e) { showError(e.message); }
    finally { pending = false; await refresh(); }
  }
  async function action(kind, extra={}) {
    // Capture the page at the click, before awaiting any network request.
    const payload = {action:kind, request_id:requestId(), ...extra};
    if (['print','check'].includes(kind)) {
      if (!job || !result || dirty || busy) return;
      payload.document_id = job.id; payload.result_id = result.base.split('/')[4];
    }
    if (['check','check-test','print','test'].includes(kind)) payload.config = config();
    if (['print','test'].includes(kind)) {
      // Print is the approval (the paper instruction sits right above it). Pages with quality
      // warnings still need an explicit "print it anyway", which the server also requires.
      const warnings = kind === 'print' ? result.warnings : [];
      if (warnings.length && !(await review(warnings))) return;
      payload.confirmed = true; payload.warnings_confirmed = true;
    }
    await exclusive(async () => {
      if (!['refresh','scan','disconnect','print','test','check','check-test'].includes(kind)) await post('config', config());
      await post('action', payload);
    });
  }
  let reviewing = false;
  function review(warnings) {
    if (reviewing) return Promise.resolve(false);
    reviewing = true;
    $('review-thumbnail').src = result.base + 'thermal.png';
    $('review-warning').textContent = warnings.join(' ');
    $('review-quality').checked = false; $('review-print').disabled = true;
    const dialog = $('print-review'); dialog.showModal();
    return new Promise(resolve => {
      const done = value => { dialog.close(); reviewing = false; resolve(value); };
      $('review-quality').onchange = () => { $('review-print').disabled = !$('review-quality').checked; };
      $('review-print').onclick = () => { if ($('review-quality').checked) done(true); };
      $('review-cancel').onclick = () => done(false);
      dialog.oncancel = e => { e.preventDefault(); done(false); };
      $('review-inspect').onclick = () => { done(false); applyZoom(true); $('paper-well').scrollIntoView({behavior:'smooth'}); };
    });
  }
  $('print-page').addEventListener('click', () => { if ($('print-page').dataset.does === 'setup') openPanel('printer-panel'); else action('print'); });
  for (const [id, kind] of Object.entries({'scan-printers':'scan','refresh-printer':'refresh','pair-printer':'pair','connect-printer':'setup','disconnect-printer':'disconnect','check-page':'check','check-test':'check-test'}))
    $(id).addEventListener('click', () => action(kind));
  $('print-test').addEventListener('click', () => { closePanel('help-panel'); action('test'); });
  $('cancel-printer').addEventListener('click', () => exclusive(() => post('cancel', {})));
  // "Fine" is the whole answer: record it, confirm the paper, and in a longer document get the next page ready.
  $('outcome-ok').addEventListener('click', () => {
    if (!state || !state.last_print || !state.paper_check) return;
    const last = state.last_print, check = state.paper_check, wasPage = last.kind === 'print' && result ? result.settings.page : 0;
    choosingAgain = false;
    exclusive(async () => {
      await post('outcome', {task_id:last.task_id, outcome:'visible'});
      await post('paper-ready', {task_id:check.task_id, confirmed:true});
      if (wasPage && job && wasPage < job.pages) goToPage(wasPage + 1);
    });
  });
  for (const button of document.querySelectorAll('[data-outcome]:not(#outcome-ok)'))
    button.addEventListener('click', () => { if (state && state.last_print) { choosingAgain = false; exclusive(() => post('outcome', {task_id:state.last_print.task_id, outcome:button.dataset.outcome})); } });
  $('outcome-back').addEventListener('click', () => { choosingAgain = true; render(); });
  $('measure-save').addEventListener('click', () => {
    const rec = state && state.last_record; if (!rec) return;
    const values = {};
    for (const axis of ['along','across']) {
      const input = $(`measured-scale-${axis}`);
      if ($(`measured-${axis}-label`).hidden || input.value === '') continue;
      if (!input.reportValidity()) return;
      values[axis] = Number(input.value);
    }
    if (!Object.keys(values).length) { showError('Enter at least one measurement from the printed scales.'); return; }
    exclusive(async () => { await post('measurement', {task_id:rec.id, measured:values}); for (const axis of ['along','across']) $(`measured-scale-${axis}`).value = ''; });
  });
  $('measure-close').addEventListener('click', () => { if (state && state.last_record) localStorage.setItem('thermalprep.measureDone', state.last_record.id); render(); });
  $('paper-ready').addEventListener('click', () => { if (state && state.paper_check) { choosingAgain = false; exclusive(() => post('paper-ready', {task_id:state.paper_check.task_id, confirmed:true})); } });
  // Paper and darkness are printer settings: saved straight away (not while printing).
  function paperChanged() { documentControls(); exclusive(async () => { await post('config', config()); $('paper-status').textContent = `Set to ${PAPER[mediaValue()].name}, ${$('printer-density').selectedOptions[0].text.toLowerCase()} darkness.`; }); }
  document.querySelectorAll('input[name=media]').forEach(el => el.addEventListener('change', paperChanged));
  $('printer-density').addEventListener('change', paperChanged);
  $('printer-device').addEventListener('change', () => { if ($('printer-device').value) $('printer-address').value = $('printer-device').value; render(); });
  $('printer-address').addEventListener('input', render);
  async function answer(reject) {
    if (!state || !state.prompt) return;
    const data = {id:state.prompt.id, value:reject ? null : state.prompt.kind === 'confirm' ? true : $('pairing-value').value};
    $('pairing-value').value = ''; await exclusive(() => post('answer', data));
  }
  $('pairing-submit').addEventListener('click', () => answer(false)); $('pairing-reject').addEventListener('click', () => answer(true));
  $('pairing-value').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); answer(false); } });
  // Very detailed pages: clean up the background first, then make the page lighter.
  $('heavy-clean').addEventListener('click', () => {
    if (!$('clean_background').checked && lookValue() !== 'photo') $('clean_background').checked = true;
    else { $('tone').value = String(Math.max(-3, Number($('tone').value) - 2)); toneChanged(); }
    markDirty(0);
  });
  document.addEventListener('preview-state', render);
  refresh();
})();
