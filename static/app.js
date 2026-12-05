'use strict';
// Thermal Prep interface: one screen. Choose a page, load paper, Print, say how it came out.
// The local server owns preparation, Bluetooth, the paper check and every safety rule; this file only asks.
const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="thermal-token"]').content;
let appUpdating = false;
let job = null, result = null, busy = false, dirty = false, preparationTimer = null, actualSize = false;
const PAPER = {101:{chip:'A4 sheets',name:'Loose A4 sheets'},103:{chip:'Folded pack',name:'Folded paper pack'}};

function message(text) { $('status').textContent = text; }
function fail(error) { $('error').textContent = error.message || String(error); $('error').hidden = false; }
function clearError() { $('error').hidden = true; }
async function api(path, body, extra={}) {
  const response = await fetch(path, {method:'POST', headers:{'X-Thermal-Token':token, ...extra}, body});
  let data; try { data = await response.json(); } catch { throw new Error('The app did not respond. Check that Thermal Prep is still running.'); }
  if (!response.ok) throw new Error(data.error || 'The request failed.');
  return data;
}
function lookValue() { return document.querySelector('input[name=look]:checked')?.value || 'diagram'; }
function sizeValue() { return document.querySelector('input[name=size]:checked')?.value || 'fit'; }
function positionValue() { return document.querySelector('input[name=position]:checked')?.value || 'middle'; }
// This printer's measured size correction (printed ÷ intended), kept on the Pi in the browser's storage.
function correction() {
  try { const c = JSON.parse(localStorage.getItem('thermalprep.correction') || '{}'); const ok = v => typeof v === 'number' && v >= 0.5 && v <= 1.5; return {across:ok(c.across) ? c.across : 1, along:ok(c.along) ? c.along : 1}; }
  catch { return {across:1, along:1}; }
}
function setLook(value) { (document.querySelector(`input[name=look][value="${value}"]`) || document.querySelector('input[name=look][value="diagram"]')).checked = true; }
function mediaValue() { return Number(document.querySelector('input[name=media]:checked')?.value || 101); }
function setMedia(value) { (document.querySelector(`input[name=media][value="${value}"]`) || document.querySelector('input[name=media][value="101"]')).checked = true; }
function loose() { return mediaValue() !== 103; }

// "Lighter or darker" is one control: brightness for pictures, the black cut-off for text.
function toneChanged() {
  const tone = Number($('tone').value);
  $('brightness').value = String(Math.round((1 - 0.08 * tone) * 100) / 100);
  $('threshold').value = String(170 + 15 * tone); $('contrast').value = '1';
  $('mode').value = lookValue() === 'text' ? 'threshold' : 'dither';
  $('tone').setAttribute('aria-valuetext', tone === 0 ? 'Normal' : tone < 0 ? `Lighter ${-tone}` : `Darker ${tone}`);
}
function settings() {
  toneChanged();
  return {page:Number($('page').value), paper:'a4', dpi:203, orientation:$('orientation').value, rotation:Number($('rotation').value),
    crop:$('crop').checked, margin:Number($('margin').value), mode:$('mode').value, threshold:Number($('threshold').value),
    brightness:Number($('brightness').value), contrast:Number($('contrast').value), coloured_lines:$('coloured_lines').checked,
    sharpen:$('sharpen').checked, clean_background:$('clean_background').checked, size:sizeValue(), position:positionValue(), ...correction()};
}

// Friendly document name: "Screenshot_20261205_143957_com_android_chrome_Chrome.jpg" → "Screenshot · 5 Dec".
const MONTHS = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
function friendlyName(name) {
  if (!name) return '';
  const base = name.replace(/\.(pdf|jpe?g|png)$/i, '');
  const dated = base.match(/^(Screenshot|IMG|PXL|Photo|Scan)[_-]?(\d{4})(\d{2})(\d{2})/i);
  if (dated) { const kind = /^screenshot/i.test(dated[1]) ? 'Screenshot' : /^scan/i.test(dated[1]) ? 'Scan' : 'Photo'; return `${kind} · ${Number(dated[4])} ${MONTHS[Number(dated[3]) - 1] || ''}`.trim(); }
  return base.replace(/_+/g, ' ').replace(/\s+/g, ' ').trim();
}

function downloads(enabled) {
  for (const id of ['download-png','download-pdf']) { const el = $(id); el.classList.toggle('disabled', !enabled); el.setAttribute('aria-disabled', String(!enabled)); el.tabIndex = enabled ? 0 : -1; if (!enabled) el.removeAttribute('href'); }
  if (enabled && result) { $('download-png').href = result.base + 'thermal.png?download=1'; $('download-pdf').href = result.base + 'thermal.pdf?download=1'; $('download-png').download = 'thermal-prepared.png'; $('download-pdf').download = 'thermal-prepared.pdf'; }
  $('download-note').textContent = enabled && result ? `Page ${result.settings.page}, exactly as it will print.` : 'Available once the page is ready.';
  document.dispatchEvent(new Event('preview-state'));
}
function setBusy(value) { busy = value; $('settings').disabled = value || !job; $('file').disabled = value; $('clear').disabled = value; documentControls(); document.dispatchEvent(new Event('preview-state')); }
function documentControls() {
  document.body.classList.toggle('has-document', !!job);
  const pages = job ? job.pages : 1, page = Number($('page').value) || 1;
  $('page-row').hidden = !job || pages <= 1;
  $('page-prev').disabled = busy || page <= 1; $('page-next').disabled = busy || page >= pages; $('page').disabled = busy;
  $('save-open').hidden = !result; $('save-open').disabled = busy || dirty || !result;
  $('preview-empty').hidden = !!result;
  const original = $('view').value === 'original';
  $('prepared').hidden = !result || original; $('original').hidden = !result || !original;
  $('prepared').classList.toggle('outdated', dirty);
  const chip = PAPER[mediaValue()]; $('paper-chip-label').textContent = chip.chip; $('paper-open').setAttribute('aria-label', `Paper: ${chip.name}. Change paper`);
  // How big it will come out, so the size can be checked before a sheet is used.
  const mm = result && result.content_mm, shrunk = result && result.settings.size === 'actual' && !result.actual_size;
  $('size-note').hidden = !mm;
  const corrected = result && result.correction && (result.correction[0] !== 1 || result.correction[1] !== 1) ? ' (corrected for this printer)' : '';
  if (mm) $('size-note').textContent = result.actual_size ? `Prints at actual size: ${Math.round(mm[0])} × ${Math.round(mm[1])} mm on A4${corrected}.` : shrunk ? `Too big for actual size, so shrunk to fit: ${Math.round(mm[0])} × ${Math.round(mm[1])} mm.` : `Fills the page: prints ${Math.round(mm[0])} × ${Math.round(mm[1])} mm.`;
  $('guide-paper').textContent = loose() ? 'Load one A4 sheet, shiny side to the print head.' : 'Check the folded pack can feed freely.';
}
// Changes apply by themselves (the server prepares the page again).
function markDirty(delay=400) {
  if (!job || busy) return;
  dirty = true; downloads(false); documentControls(); message('Updating the preview…');
  clearTimeout(preparationTimer); preparationTimer = setTimeout(() => convert(), delay);
}
async function upload(file) {
  if (!file || busy) return;
  clearError();
  if (!/\.(pdf|jpe?g|png)$/i.test(file.name)) return fail(new Error('Choose a PDF, JPG or PNG.'));
  if (file.size > 25 * 1024 * 1024 || !file.size) return fail(new Error('Choose a PDF, JPG or PNG under 25 MB.'));
  setBusy(true); downloads(false); message('Opening your file…');
  try {
    job = await api('/api/upload', file, {'Content-Type':file.type || 'application/octet-stream', 'X-Filename':encodeURIComponent(file.name)});
    result = null;
    $('filename').textContent = friendlyName(job.name); $('filename').title = job.name;
    $('document').hidden = false; $('dropzone').hidden = true; $('adjust').hidden = false;
    $('page').value = '1'; $('page').max = job.pages; $('page-count').textContent = `of ${job.pages}`;
    // Photos of documents print best with the background cleaned; real photos keep their shading.
    setLook('diagram'); $('tone').value = '0'; $('clean_background').checked = true; $('sharpen').checked = true; $('coloured_lines').checked = false; toneChanged();
    setBusy(false); await convert();
  } catch (error) { fail(error); message(''); setBusy(false); downloads(!!result && !dirty); }
  finally { $('file').value = ''; }
}
function imageLoaded(element, url) { return new Promise((resolve, reject) => { element.onload = resolve; element.onerror = () => reject(new Error('The preview could not be loaded. Try again.')); element.src = url; }); }
async function convert(comparison=null) {
  clearTimeout(preparationTimer);
  if (!job || busy) return;
  if (!$('margin').checkValidity()) { $('margin').reportValidity(); return; }
  clearError(); setBusy(true); downloads(false); message('Getting your page ready…');
  try {
    const data = await api('/api/convert', JSON.stringify({id:job.id, settings:settings(), comparison}), {'Content-Type':'application/json'});
    await Promise.all([imageLoaded($('original'), data.base + 'original.png'), imageLoaded($('prepared'), data.base + 'thermal.png')]);
    result = data; dirty = false;
    applyZoom(actualSize); downloads(true);
    message(data.black_pixels ? '' : 'This page is blank. Choose another page or make it darker.');
  } catch (error) { dirty = true; fail(error); message(''); }
  finally { setBusy(false); }
}
function applyZoom(value) {
  actualSize = value; $('paper-well').classList.toggle('zoomed', value);
  $('zoom').setAttribute('aria-pressed', String(value)); $('zoom').setAttribute('aria-label', value ? 'Fit to the screen' : 'Show actual size');
  $('zoom-icon').setAttribute('d', value ? 'M3 8h5V3M21 8h-5V3M16 21v-5h5M3 16h5v5' : 'M8 3H3v5M16 3h5v5M21 16v5h-5M8 21H3v-5');
}
async function reset() {
  clearTimeout(preparationTimer);
  if (busy) return; clearError(); setBusy(true);
  try {
    await api('/api/reset', ''); job = null; result = null; dirty = false; downloads(false);
    $('document').hidden = true; $('adjust').hidden = true; $('dropzone').hidden = false;
    $('original').removeAttribute('src'); $('prepared').removeAttribute('src'); message('');
  } catch (error) { fail(error); } finally { setBusy(false); }
}
$('file').addEventListener('change', event => upload(event.target.files[0]));
$('clear').addEventListener('click', reset);
// Pages: arrows either side of the number.
function goToPage(page) { if (!job) return; $('page').value = String(Math.max(1, Math.min(job.pages, page))); documentControls(); markDirty(0); }
$('page-prev').addEventListener('click', () => goToPage(Number($('page').value) - 1));
$('page-next').addEventListener('click', () => goToPage(Number($('page').value) + 1));
$('page').addEventListener('change', () => goToPage(Number($('page').value) || 1));
// Adjust
document.querySelectorAll('input[name=look]').forEach(el => el.addEventListener('change', () => { const look = lookValue(); $('clean_background').checked = look !== 'photo'; $('sharpen').checked = true; toneChanged(); markDirty(0); }));
document.querySelectorAll('input[name=size],input[name=position]').forEach(el => el.addEventListener('change', () => markDirty(0)));
$('tone').addEventListener('input', toneChanged);
$('tone').addEventListener('change', () => markDirty(0));
for (const id of ['orientation','rotation','crop','sharpen','coloured_lines','clean_background','margin']) $(id).addEventListener('change', () => markDirty(0));
$('make-comparison').addEventListener('click', () => { if (!$('detail-x').reportValidity() || !$('detail-y').reportValidity()) return; convert({x:Number($('detail-x').value), y:Number($('detail-y').value)}); });
$('normal-page').addEventListener('click', () => convert());
// Preview
$('view').addEventListener('change', documentControls);
$('zoom').addEventListener('click', () => applyZoom(!actualSize));
// Drop a file anywhere on the document card or the start area.
for (const target of [$('dropzone')]) {
  for (const event of ['dragenter','dragover']) target.addEventListener(event, e => { e.preventDefault(); if (!busy) target.classList.add('dragging'); });
  for (const event of ['dragleave','drop']) target.addEventListener(event, e => { e.preventDefault(); target.classList.remove('dragging'); });
  target.addEventListener('drop', e => upload(e.dataTransfer.files[0]));
}
// Prevent an accidental drop outside the target from navigating away from the app.
document.addEventListener('dragover', e => e.preventDefault()); document.addEventListener('drop', e => e.preventDefault());

// Side panels (printer, paper, help): one way to open and close them. Escape closes.
const PANELS = {'printer-panel':'printer-open', 'paper-panel':'paper-open', 'help-panel':'help-open'};
let panelOpener = null;
function openPanel(id) { for (const other of Object.keys(PANELS)) if (other !== id && $(other).open) closePanel(other); closeSave(); panelOpener = $(PANELS[id]); if (id === 'paper-panel') $('paper-status').textContent = ''; if (!$(id).open) $(id).showModal(); $(PANELS[id]).setAttribute('aria-expanded', 'true'); }
function panelClosed(id) { if ($(PANELS[id]).getAttribute('aria-expanded') !== 'true') return; $(PANELS[id]).setAttribute('aria-expanded', 'false'); (panelOpener || $(PANELS[id])).focus({preventScroll:true}); panelOpener = null; }
function closePanel(id) { if (!$(id).open) return false; $(id).close(); panelClosed(id); return true; }
for (const [id, opener] of Object.entries(PANELS)) {
  $(opener).addEventListener('click', () => openPanel(id));
  $(id.split('-')[0] + '-close').addEventListener('click', () => closePanel(id));
  $(id).addEventListener('close', () => panelClosed(id));
  $(id).addEventListener('cancel', event => { event.preventDefault(); closePanel(id); });
  $(id).addEventListener('click', event => { const r = $(id).getBoundingClientRect(); if (event.target === $(id) && (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom)) closePanel(id); });
}
// Saving a copy
function closeSave() { if (!$('downloads').open) return false; $('downloads').close(); $('save-open').setAttribute('aria-expanded', 'false'); $('save-open').focus({preventScroll:true}); return true; }
$('save-open').addEventListener('click', () => { $('downloads').showModal(); $('save-open').setAttribute('aria-expanded', 'true'); });
$('save-close').addEventListener('click', closeSave);
$('downloads').addEventListener('cancel', event => { event.preventDefault(); closeSave(); });
$('downloads').addEventListener('click', event => { const r = $('downloads').getBoundingClientRect(); if (event.target === $('downloads') && (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom)) closeSave(); });
for (const id of ['download-png','download-pdf']) $(id).addEventListener('click', event => { if ($(id).classList.contains('disabled')) event.preventDefault(); else setTimeout(closeSave, 0); });
document.querySelectorAll('input[name=media]').forEach(el => el.addEventListener('change', documentControls));
downloads(false); toneChanged(); documentControls();

// Correct the print size: compare the last page's intended size with what the ruler says.
function lastExpected() {
  if (!result || !result.content_mm) return null;
  const [x, y] = result.content_mm;
  return result.orientation === 'landscape' ? {across:y, along:x} : {across:x, along:y};
}
function showCorrection() {
  const c = correction(), e = lastExpected();
  $('correction-expected').textContent = e ? `Your last page should measure ${Math.round(e.across)} mm across and ${Math.round(e.along)} mm along the paper.` : 'Prepare a page first, then measure its print.';
  $('save-correction').disabled = !e;
  $('correction-status').textContent = c.across === 1 && c.along === 1 ? 'No correction yet.' : `Current correction: across ${Math.round(c.across * 1000) / 10}%, along ${Math.round(c.along * 1000) / 10}%.`;
}
$('save-correction').addEventListener('click', () => {
  const e = lastExpected(), c = correction();
  const across = Number($('measured-across').value), along = Number($('measured-along').value);
  if (!e || !$('measured-across').reportValidity() || !$('measured-along').reportValidity() || !across || !along) return;
  const next = {across:c.across * across / e.across, along:c.along * along / e.along};
  if ([next.across, next.along].some(v => v < 0.5 || v > 1.5)) { $('correction-status').textContent = 'Those measurements are too different from the page to be right. Check them and try again.'; return; }
  next.across = Math.round(next.across * 10000) / 10000; next.along = Math.round(next.along * 10000) / 10000;
  localStorage.setItem('thermalprep.correction', JSON.stringify(next));
  $('measured-across').value = ''; $('measured-along').value = '';
  showCorrection(); $('correction-status').textContent += ' Saved. The page is being prepared again.'; markDirty(0);
});
$('reset-correction').addEventListener('click', () => { localStorage.removeItem('thermalprep.correction'); showCorrection(); markDirty(0); });
document.getElementById('size-correction').addEventListener('toggle', showCorrection);
document.addEventListener('preview-state', showCorrection);
showCorrection();

