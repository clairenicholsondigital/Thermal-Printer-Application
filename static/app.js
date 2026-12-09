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
function layoutValue() { return document.querySelector('input[name=layout]:checked')?.value || 'top'; }
// This printer's size correction (printed ÷ intended). Kept on the Pi; the standard F11 setting until one is measured.
let sizeCorrection = null;
let correctionReady;
let correctionError = '';
const pdfActual = () => !!job && job.kind === 'pdf' && sizeValue() === 'actual';
function correction() { return sizeCorrection ? {across:sizeCorrection.across, along:sizeCorrection.along} : {across:1, along:1}; }
async function loadCorrection() {
  try {
    const r = await fetch('/api/size-correction', {cache:'no-store', signal:AbortSignal.timeout(10000)});
    if (!r.ok) throw new Error('The print size settings could not be loaded. Reload the app to try again.');
    const data = await r.json();
    if (![data.across, data.along].every(v => Number.isFinite(v) && v >= 0.5 && v <= 1.5)) throw new Error('The print size settings could not be read. Reload the app.');
    sizeCorrection = data;
  } catch { correctionError = 'The print size settings could not be loaded. Reload the app to try again.'; showCorrection(); return false; }
  // 1.4.2 kept a measured correction in this browser: move it onto the Pi once.
  const old = localStorage.getItem('thermalprep.correction');
  if (old) {
    try { const c = JSON.parse(old); if (sizeCorrection && !sizeCorrection.saved) sizeCorrection = await api('/api/size-correction', JSON.stringify({across:c.across, along:c.along}), {'Content-Type':'application/json'}); } catch {}
    localStorage.removeItem('thermalprep.correction');
  }
  showCorrection(); return true;
}
function setChoice(name, value) { const input = document.querySelector(`input[name=${name}][value="${value}"]`); if (input) input.checked = true; }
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
  const values = {page:Number($('page').value), paper:'a4', dpi:203, orientation:$('orientation').value, rotation:Number($('rotation').value),
    crop:$('crop').checked, margin:Number($('margin').value), mode:$('mode').value, threshold:Number($('threshold').value),
    brightness:Number($('brightness').value), contrast:Number($('contrast').value), coloured_lines:$('coloured_lines').checked,
    sharpen:$('sharpen').checked, clean_background:$('clean_background').checked, size:sizeValue(), position:positionValue(), ...correction(),
    layout:layoutValue(), scale_marks:$('scale_marks').checked};
  return pdfActual() ? {...values, across:1, along:1, crop:false, rotation:0, orientation:'auto'} : values;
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
  const originalPage = pdfActual();
  document.querySelector('input[name=position]').closest('fieldset').hidden = originalPage;
  $('layout-choice').hidden = !originalPage; $('scale-choice').hidden = !originalPage;
  for (const id of ['orientation','rotation','crop','margin']) $(id).closest('label').hidden = originalPage;
  $('orientation').closest('.field-pair').hidden = originalPage;
  $('comparison-tools').hidden = originalPage;
  $('size-correction').hidden = originalPage;
  const chip = PAPER[mediaValue()]; $('paper-chip-label').textContent = chip.chip; $('paper-open').setAttribute('aria-label', `Paper: ${chip.name}. Change paper`);
  // How big it will come out, so the size can be checked before a sheet is used.
  const mm = result && result.content_mm, shrunk = result && result.settings.size === 'actual' && !result.actual_size;
  $('size-note').hidden = !mm;
  const corrected = !result || !result.correction || (result.correction[0] === 1 && result.correction[1] === 1) ? '' : sizeCorrection && sizeCorrection.saved ? ' (corrected for this printer)' : ' (standard F11 setting)';
  if (result && result.size_contract === 'f11-a4-pdf-actual-v1') {
    $('size-note').hidden = false;
    $('size-note').textContent = actualSizeNote(result);
  } else if (mm) $('size-note').textContent = result.actual_size ? `Prints at actual size: ${Math.round(mm[0])} × ${Math.round(mm[1])} mm on A4${corrected}.` : shrunk ? `Too big for actual size, so shrunk to fit: ${Math.round(mm[0])} × ${Math.round(mm[1])} mm.`
    // The F11 driver fits a full A4 picture into 1,601 of its 1,680 dots, so Fill A4 prints at about 95.3%.
    : `Fills the page: prints about ${Math.round(mm[0] * DRIVER_FIT)} × ${Math.round(mm[1] * DRIVER_FIT)} mm.`;
  $('guide-paper').textContent = loose() ? 'Load one A4 sheet, shiny side to the print head.' : 'Check the folded pack can feed freely.';
}
const DRIVER_FIT = 1601 / 1680;
const mmText = v => `${Math.round(v * 10) / 10}`;
// What the printer is told to print, from the prepared page. Measured size is recorded after printing.
function actualSizeNote(r) {
  if (!r.drawing) return 'Actual size: nothing to print on this page.';
  const [across, along] = r.drawing.mm_at_203dpi;
  const where = r.layout === 'top' ? `long side across${r.drawing.turned ? ' (turned a quarter turn)' : ''}, 10 mm from the top` : 'where it is on the PDF page';
  const scales = r.scales || {}, names = {along:'along the paper', across:'across'};
  const ruler = Object.keys(scales).length ? ` Measuring scales: ${Object.entries(scales).map(([k, v]) => `${v.mm} mm ${names[k]}`).join(', ')}.` : '';
  return `Actual size: ${mmText(across)} mm across × ${mmText(along)} mm along the paper, ${where}.${ruler}`;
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
    startDocument();
    // Photos of documents print best with the background cleaned; real photos keep their shading.
    setChoice('layout', 'top'); $('scale_marks').checked = true;
    setLook('diagram'); $('tone').value = '0'; $('clean_background').checked = true; $('sharpen').checked = true; $('coloured_lines').checked = false; toneChanged();
    setBusy(false); await convert();
  } catch (error) { fail(error); message(''); setBusy(false); downloads(!!result && !dirty); }
  finally { $('file').value = ''; }
}
function startDocument() {
  result = null;
  $('filename').textContent = friendlyName(job.name); $('filename').title = job.name;
  $('document').hidden = false; $('dropzone').hidden = true; $('adjust').hidden = false;
  $('page').value = '1'; $('page').max = job.pages; $('page-count').textContent = `of ${job.pages}`;
}
const isSizeCheck = () => !!job && job.name === 'Size check sheet.pdf';
// The size check sheet: two long, exact lines, printed at actual size, crisp black and white.
async function openSizeCheck() {
  if (busy) return;
  clearError(); setBusy(true); downloads(false); message('Opening the size check sheet…');
  try {
    job = await api('/api/size-check', '');
    startDocument();
    // The sheet's own lines are its scales: keep it exactly where it is on the page.
    setLook('text'); setChoice('size', 'actual'); setChoice('position', 'middle'); setChoice('layout', 'page'); $('scale_marks').checked = false; $('tone').value = '0';
    $('clean_background').checked = false; $('sharpen').checked = false; $('coloured_lines').checked = false; $('crop').checked = true; toneChanged();
    setBusy(false); await convert();
  } catch (error) { fail(error); message(''); setBusy(false); }
}
function imageLoaded(element, url) { return new Promise((resolve, reject) => { element.onload = resolve; element.onerror = () => reject(new Error('The preview could not be loaded. Try again.')); element.src = url; }); }
async function convert(comparison=null) {
  clearTimeout(preparationTimer);
  if (!job || busy) return;
  if (!pdfActual() && !$('margin').checkValidity()) { $('margin').reportValidity(); return; }
  clearError(); setBusy(true); downloads(false); message('Getting your page ready…');
  try {
    if (!pdfActual() && !await correctionReady) throw new Error(correctionError || 'The print size settings could not be loaded. Reload the app.');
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
document.querySelectorAll('input[name=size],input[name=position],input[name=layout]').forEach(el => el.addEventListener('change', () => markDirty(0)));
$('tone').addEventListener('input', toneChanged);
$('tone').addEventListener('change', () => markDirty(0));
for (const id of ['orientation','rotation','crop','sharpen','coloured_lines','clean_background','margin','scale_marks']) $(id).addEventListener('change', () => markDirty(0));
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

// Correct the print size: on the size check sheet (best: two long exact lines) or on the last page printed.
function lastExpected() {
  if (isSizeCheck() && result) return {across:170, along:180, sheet:true};
  if (!result || !result.content_mm) return null;
  const [x, y] = result.content_mm;
  return result.orientation === 'landscape' ? {across:y, along:x} : {across:x, along:y};
}
const percent = v => `${Math.round(v * 1000) / 10}%`;
function showCorrection() {
  const e = lastExpected();
  $('correction-expected').textContent = !e ? 'Print the size check sheet (or any page at Actual size), then measure it.'
    : e.sheet ? 'On the size check sheet, measure the line across (0 to 17, should be 170 mm) and the line along the paper (0 to 18, should be 180 mm).'
    : `Your last page should measure ${Math.round(e.across)} mm across and ${Math.round(e.along)} mm along the paper.`;
  $('save-correction').disabled = !e || !sizeCorrection;
  if (!sizeCorrection) { $('correction-status').textContent = correctionError; return; }
  $('correction-status').textContent = sizeCorrection.saved ? `Correction for this printer: across ${percent(sizeCorrection.across)}, along ${percent(sizeCorrection.along)}.`
    : `Standard F11 setting: across ${percent(sizeCorrection.across)}, along ${percent(sizeCorrection.along)}. Print the size check sheet to fine-tune it for this printer.`;
  $('reset-correction').hidden = !sizeCorrection.saved;
}
$('size-check').addEventListener('click', () => { closePanel('help-panel'); openSizeCheck(); });
$('save-correction').addEventListener('click', async () => {
  const e = lastExpected(), c = correction();
  const across = Number($('measured-across').value), along = Number($('measured-along').value);
  if (!e || !$('measured-across').reportValidity() || !$('measured-along').reportValidity() || !across || !along) return;
  const next = {across:Math.round(c.across * across / e.across * 10000) / 10000, along:Math.round(c.along * along / e.along * 10000) / 10000};
  try { sizeCorrection = await api('/api/size-correction', JSON.stringify(next), {'Content-Type':'application/json'}); }
  catch (error) { $('correction-status').textContent = error.message; return; }
  $('measured-across').value = ''; $('measured-along').value = '';
  showCorrection(); $('correction-status').textContent += ' Saved on this Pi. The page is being prepared again.'; markDirty(0);
});
$('reset-correction').addEventListener('click', async () => {
  try { sizeCorrection = await api('/api/size-correction', JSON.stringify({reset:true}), {'Content-Type':'application/json'}); } catch (error) { $('correction-status').textContent = error.message; return; }
  showCorrection(); markDirty(0);
});
document.getElementById('size-correction').addEventListener('toggle', showCorrection);
document.addEventListener('preview-state', showCorrection);
correctionReady = loadCorrection();
