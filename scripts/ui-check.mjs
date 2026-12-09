// Browser check for the Thermal Prep screen. Runs the real local server (upload and page preparation are
// real), and answers the printer and update requests with a simulated printer that enforces the same rules
// as printer_service.py: Print needs confirmed:true, pages with warnings need warnings_confirmed:true,
// a print leaves a paper check that must be confirmed, and results are recorded only after a print finishes.
// Not exercised: Bluetooth, the Rongta driver, GitHub. Run: npm run test:ui (needs python3 with Pillow/reportlab).
import { chromium } from 'playwright-core';
import { spawn } from 'node:child_process';
import { existsSync, readdirSync, mkdirSync, mkdtempSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import net from 'node:net';
import assert from 'node:assert/strict';

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), '..');
const FIXTURES = path.join(ROOT, 'tests/ui-fixtures');
const output = process.env.UI_ARTIFACTS || path.join(tmpdir(), 'thermal-prep-ui');
mkdirSync(output, {recursive:true});
const roots = [path.join(process.env.HOME || '', '.cache/ms-playwright'), '/opt/pw-browsers'];
const chrome = process.env.UI_CHROME || roots.flatMap(root => existsSync(root) ? readdirSync(root).filter(n => /^chromium-\d+$/.test(n)).sort().reverse().flatMap(n => ['chrome-linux64/chrome','chrome-linux/chrome'].map(p => path.join(root, n, p))) : []).filter(existsSync)[0];
const python = process.env.PYTHON || 'python3';
const port = await new Promise(resolve => { const s = net.createServer().listen(0, () => { const p = s.address().port; s.close(() => resolve(p)); }); });
const home = mkdtempSync(path.join(tmpdir(), 'thermal-prep-home-'));
const server = spawn(python, ['app.py', '--port', String(port)], {cwd:ROOT, env:{...process.env, HOME:home, PYTHONPATH:ROOT}, stdio:['ignore','pipe','pipe']});
await new Promise((resolve, reject) => { server.stdout.on('data', d => { if (String(d).includes('Thermal Prep:')) resolve(); }); server.on('exit', code => reject(new Error('server exited ' + code))); setTimeout(() => reject(new Error('server did not start')), 15000); });
const BASE = `http://127.0.0.1:${port}`;
let checks = 0;
const ACTUAL_TOP = /^Actual size: [\d.]+ mm across × [\d.]+ mm along the paper, long side across(?: \(turned a quarter turn\))?, 10 mm from the top\. Measuring scales: 50 mm along the paper, 50 mm across\.$/;
const SCALES = {along:{mm:50, dots:400, nominal_mm_at_203dpi:50.04}, across:{mm:50, dots:400, nominal_mm_at_203dpi:50.04}};
const ok = (value, text) => { assert(value, text); checks++; };
const eq = (a, b, text) => { assert.deepEqual(a, b, text); checks++; };

// ── Simulated printer service (same rules as printer_service.py) ──
function printer() {
  const s = {config:{address:'E2:BF:FB:66:30:50', channel:1, media:101, density:8, print_mode:5, chunk_size:256, pause_ms:50},
    task:null, driver:{ready:true, message:'Rongta F11 driver installed.'}, discovery:{adapters:[], devices:[{name:'F11', address:'E2:BF:FB:66:30:50', paired:true, trusted:true}]},
    bluetooth_error:null, connection:{connected:false, address:null, channel:null, last_error:null}, prompt:null, pairing_display:null,
    last_print:null, paper_check:null, config_warning:null, readiness:null, last_record:null, journal_error:null};
  const log = [];
  let n = 0;
  // Changes made by the test are numbered; a status reply records the newest change it includes.
  const sync = {changed:0, served:0};
  const id = () => 'task' + (++n).toString().padStart(4, '0');
  return {s, log, sync,
    handle(pathname, body) {
      log.push({path:pathname, body});
      const active = s.task && s.task.status === 'running';
      const fail = text => ({status:400, json:{error:text}});
      if (pathname === '/api/printer/status') { sync.served = sync.changed; return {json:s}; }
      if (pathname === '/api/printer/config') { if (active) return fail('Wait for the current printer operation to finish before changing its settings.'); s.config = {...s.config, ...body}; return {json:s}; }
      if (pathname === '/api/printer/cancel') { if (active) s.task.status = 'cancelled'; return {json:s}; }
      if (pathname === '/api/printer/answer') { s.prompt = null; return {json:{ok:true}}; }
      if (pathname === '/api/printer/paper-ready') {
        if (active || !s.paper_check || body.task_id !== s.paper_check.task_id || body.confirmed !== true) return fail('Confirm the current paper check after printing has stopped.');
        s.paper_check = null; return {json:{ok:true}};
      }
      if (pathname === '/api/printer/outcome') {
        if (!['visible','blank','stuck','no-response','distorted'].includes(body.outcome)) return fail('Choose one of the displayed print results.');
        if (active || !s.last_print || body.task_id !== s.last_print.task_id) return fail('That print result is no longer current.');
        if (body.outcome !== 'visible') s.paper_check = {status:'uncertain', task_id:s.paper_check ? s.paper_check.task_id : s.last_print.task_id};
        s.last_print.outcome = body.outcome; return {json:{ok:true}};
      }
      if (pathname === '/api/printer/measurement') {
        const rec = s.last_record;
        if (active) return fail('Measure the sheet after printing has stopped.');
        if (!rec || body.task_id !== rec.id || rec.kind !== 'print') return fail('That print is no longer in the print history.');
        const results = {};
        for (const [axis, value] of Object.entries(body.measured || {})) {
          const scale = rec.page.scales[axis];
          if (!scale) return fail('That print has no measuring scale in this direction.');
          if (typeof value !== 'number' || value < 1 || value > 300) return fail('Enter each measurement in millimetres, between 1 and 300.');
          const difference = Math.round((value - scale.nominal_mm_at_203dpi) * 100) / 100;
          results[axis] = {measured_mm:value, commanded_mm:scale.nominal_mm_at_203dpi, scale_mm:scale.mm, dots:scale.dots, difference_mm:difference,
            percent:Math.round(10000 * value / scale.nominal_mm_at_203dpi) / 100, within_tolerance:Math.abs(difference) <= 0.5};
        }
        if (!Object.keys(results).length) return fail('Enter the measured length of the scale along the paper, across, or both.');
        rec.measurements = [...(rec.measurements || []), {at:Date.now() / 1000, tolerance_mm:0.5, results}];
        return {json:rec};
      }
      if (pathname === '/api/printer/action') {
        if (active) return fail('A printer operation is already running. It will not be started twice.');
        if (['print','test'].includes(body.action)) {
          if (s.paper_check) return fail('Check the previous print and confirm a fresh sheet before printing again.');
          if (body.confirmed !== true || !body.config) return fail('Review the page and printer settings before printing.');
        }
        if (['check','check-test'].includes(body.action) && s.paper_check) return fail('Finish the previous paper check before opening another connection.');
        s.task = {id:id(), kind:body.action, status:'running', message:'Starting…', sent:0, total:0};
        return {status:202, json:{task_id:s.task.id, duplicate:false}};
      }
      return {status:404, json:{error:'Not found.'}};
    },
    // Test helpers move the simulated task on, as the real worker thread would.
    sending(sent, total) { Object.assign(s.task, {message:`Sending printer data: ${sent} of ${total} bytes.`, sent, total}); },
    waitingForPage() { Object.assign(s.task, {message:'All data sent. Waiting for the printer to finish the page and feed it out. Do not switch it off.', sent:s.task.total}); },
    finishPrint() { s.paper_check = {status:'check', task_id:s.task.id}; s.last_print = {task_id:s.task.id, kind:s.task.kind, outcome:'unconfirmed'}; Object.assign(s.task, {status:'sent', message:'Data sent. Check the paper and record the result below; the printer has not confirmed a successful print.'}); },
    // The real service keeps a journal entry per print; Actual-size PDFs carry their measuring scales.
    journal(scales) { s.last_record = {id:s.last_print.task_id, kind:'print', status:'sent', page:{scales}, measurements:[]}; },
    finish(message='Printer setup refreshed.') { Object.assign(s.task, {status:'done', message}); },
  };
}
function updates() {
  const s = {status:'idle', message:'Check GitHub for a new version.', current:'1.4.0', enabled:true, restart_required:false, available:null, can_restore:false};
  const log = [];
  return {s, log, handle(pathname, body) {
    log.push({path:pathname, body});
    if (pathname === '/api/updates/status') return {json:s};
    if (pathname === '/api/updates/action') { if (body.action === 'check') { s.status = 'checking'; } return {json:s}; }
    return {status:404, json:{}};
  }};
}

const browser = await chromium.launch({executablePath:chrome, headless:true, args:['--no-sandbox']});
async function open({width, height, touch, correctionReply}) {
  const context = await browser.newContext({viewport:{width, height}, isMobile:false, hasTouch:touch});
  const page = await context.newPage(); page.setDefaultTimeout(8000);
  const errors = []; page.on('pageerror', e => errors.push(e.message));
  const p = printer(), u = updates(), converts = [];
  if (correctionReply) await page.route('**/api/size-correction',async route=>route.fulfill(await correctionReply));
  await page.route('**/api/printer/**', async route => {
    const url = new URL(route.request().url()); const body = route.request().postData() ? JSON.parse(route.request().postData()) : {};
    const r = p.handle(url.pathname, body); await route.fulfill({status:r.status || 200, contentType:'application/json', body:JSON.stringify(r.json)});
  });
  await page.route('**/api/updates/**', async route => {
    const url = new URL(route.request().url()); const body = route.request().postData() ? JSON.parse(route.request().postData()) : {};
    const r = u.handle(url.pathname, body); await route.fulfill({status:r.status || 200, contentType:'application/json', body:JSON.stringify(r.json)});
  });
  page.on('request', r => { if (r.url().endsWith('/api/convert')) converts.push(JSON.parse(r.postData())); });
  page.printerSync = p.sync;
  await page.goto(BASE + '/');
  return {context, page, errors, p, u, converts};
}
// Wait for the screen's next printer-status poll to arrive and be drawn (not a fixed delay).
// Wait until the screen has received a status reply that includes every change made so far, then let it draw.
const settle = async page => {
  const sync = page.printerSync, target = ++sync.changed, deadline = Date.now() + 12000;
  while (sync.served < target) { if (Date.now() > deadline) throw new Error('no status reply after the change'); await page.waitForTimeout(50); }
  await page.waitForTimeout(200);
};
async function layout(page, name, width) {
  ok(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth), `${name} overflows at ${width}`);
  const clipped = await page.evaluate(() => [...document.querySelectorAll('.chip-text>span,button,.button-link,#filename')].filter(e => e.checkVisibility() && e.scrollWidth > e.clientWidth + 1 && !e.matches('#filename')).map(e => e.textContent.trim()));
  eq(clipped, [], `${name} has clipped labels at ${width}`);
  await page.screenshot({path:`${output}/${name}-${width}.png`, fullPage:true});
}
async function upload(page, file) { await page.setInputFiles('#file', path.join(FIXTURES, file)); await page.locator('#prepared').waitFor({state:'visible'}); await page.waitForFunction(() => !document.getElementById('settings').disabled); }
const lastAction = p => p.log.filter(e => e.path === '/api/printer/action').at(-1)?.body;
// Do something that changes the page, then wait for the new preview to be requested and ready.
async function applied(page, converts, work) {
  const before = converts.length; await work();
  await page.waitForFunction(() => true); for (let i = 0; i < 80 && converts.length === before; i++) await page.waitForTimeout(50);
  assert(converts.length > before, 'the change was applied'); checks++;
  await page.waitForFunction(() => !document.getElementById('settings').disabled && !document.getElementById('prepared').classList.contains('outdated'));
  return converts.at(-1).settings;
}

try {
  // Delayed/failed size-setting loads cannot silently prepare a picture with unity scaling.
  let releaseCorrection;
  const delayedReply = new Promise(resolve=>{releaseCorrection=resolve;});
  const delayed = await open({width:390,height:844,touch:true,correctionReply:delayedReply});
  await delayed.page.setInputFiles('#file',path.join(FIXTURES,'board-50x30mm.png'));
  await delayed.page.waitForFunction(()=>job && busy);
  eq(delayed.converts.length,0,'preparation waits for size settings');
  releaseCorrection({json:{across:0.91,along:0.83,saved:true}});
  await delayed.page.waitForFunction(()=>result&&!busy);
  eq([delayed.converts[0].settings.across,delayed.converts[0].settings.along],[0.91,0.83]);
  await delayed.context.close();
  const failed = await open({width:390,height:844,touch:true,correctionReply:Promise.resolve({status:503,json:{error:'unavailable'}})});
  await failed.page.setInputFiles('#file',path.join(FIXTURES,'board-50x30mm.pdf'));
  await failed.page.locator('#error').waitFor({state:'visible'});
  eq(failed.converts.length,0,'failed size-setting load does not silently prepare a scaled job');
  ok(await failed.page.locator('#print-page').isDisabled());
  await failed.page.locator('#adjust').evaluate(el=>el.open=true);
  await applied(failed.page,failed.converts,()=>failed.page.locator('label.look').filter({has:failed.page.locator('input[name=size][value=actual]')}).click());
  eq([failed.converts[0].settings.across,failed.converts[0].settings.along],[1,1],'PDF actual size is independent of saved corrections');
  ok(ACTUAL_TOP.test(await failed.page.locator('#size-note').textContent()),'actual size says what it commands');
  eq([failed.converts.at(-1).settings.layout,failed.converts.at(-1).settings.scale_marks],['top',true],'top layout and scales by default');
  await Promise.all([failed.page.waitForResponse(r=>r.url().endsWith('/api/printer/action')),failed.page.locator('#print-page').click()]);
  failed.p.finishPrint();failed.p.journal(SCALES);await settle(failed.page);
  ok(await failed.page.locator('#measure').isHidden(),'measuring waits until the print has an answer');
  await failed.page.locator('#outcome-squashed').click();
  await failed.page.waitForFunction(()=>document.getElementById('outcome-title').textContent==='Printed squashed');
  ok((await failed.page.locator('#recovery').textContent()).includes('Measure the scales printed beside the drawing'),'PDF print guidance points to the scales');
  // Measure the printed scales: recorded against this print, nothing else changes.
  await failed.page.locator('#measure').waitFor({state:'visible'});
  eq(await failed.page.locator('#measure-text').textContent(),'Measure each scale from its first long tick to its last. They should be 50 mm along the paper and 50 mm across.');
  ok(await failed.page.evaluate(()=>{const r=document.getElementById('recovery').getBoundingClientRect(),m=document.getElementById('measure').getBoundingClientRect();return r.bottom<=m.top;}),'the paper step comes before measuring');
  ok(await failed.page.evaluate(()=>Math.abs(document.getElementById('measured-scale-along').getBoundingClientRect().top-document.getElementById('measured-scale-across').getBoundingClientRect().top)<1),'measurement inputs line up');
  await failed.page.locator('#measured-scale-along').fill('46');await failed.page.locator('#measured-scale-across').fill('50');
  await Promise.all([failed.page.waitForResponse(r=>r.url().endsWith('/api/printer/measurement')),failed.page.locator('#measure-save').click()]);
  await failed.page.waitForFunction(()=>document.getElementById('measure-result').textContent.includes('short'));
  const verdict = await failed.page.locator('#measure-result').textContent();
  ok(verdict.startsWith('Along the paper: 46 mm, 4.0 mm short (91.93% of 50.04 mm). Across: 50 mm, correct (within 0.5 mm).'),verdict);
  ok(await failed.page.locator('#measure-result').evaluate(el=>el.classList.contains('off')));
  eq(failed.p.log.filter(e=>e.path==='/api/printer/measurement').at(-1).body,{task_id:failed.p.s.last_record.id,measured:{along:46,across:50}});
  await layout(failed.page,'measure',390);
  await failed.page.locator('#measure-close').click();
  ok(await failed.page.locator('#measure').isHidden(),'Done puts the measuring card away');
  ok(!(await failed.page.locator('#recovery').textContent()).includes('Correct the print size'));
  await failed.context.close();
  for (const size of [{width:360, height:800, touch:true}, {width:390, height:844, touch:true}, {width:480, height:800, touch:true}, {width:800, height:480, touch:true}, {width:1024, height:600, touch:true}, {width:1280, height:800, touch:false}, {width:1440, height:900, touch:false}, {width:1920, height:1080, touch:false}]
    .filter(s => !process.env.UI_WIDTHS || process.env.UI_WIDTHS.split(',').includes(String(s.width)))) {
    const W = size.width;
    const {context, page, errors, p, u, converts} = await open(size);
    await settle(page);
    // ── Start: one screen, Printer and Paper say what is set ──
    eq(await page.locator('#printer-chip-label').textContent(), 'Ready');
    eq(await page.locator('#paper-chip-label').textContent(), 'A4 sheets');
    ok(await page.locator('#dropzone').isVisible()); ok(await page.locator('#print-bar').isHidden());
    eq(await page.locator('.dropzone-button').textContent(), 'Choose a file');
    eq(await page.locator('h1,.intro,.metrics,#connection-badge,#check-page:visible').count(), 0, 'old intro, metrics and checks are gone from the main screen');
    // Updates are checked by themselves when the app opens.
    ok(u.log.some(e => e.path === '/api/updates/action' && e.body.action === 'check'), 'automatic update check');
    await layout(page, 'start', W);

    // ── A grey photo of a page: cleaned, ready, Print is the approval ──
    await upload(page, 'grey-photo-of-music.jpg');
    eq(await page.locator('#filename').textContent(), 'grey-photo-of-music');
    eq(converts.at(-1).settings.clean_background, true); eq(converts.at(-1).settings.mode, 'dither');
    ok(await page.locator('#page-row').isHidden(), 'no page arrows for one page');
    eq(await page.locator('#print-label').textContent(), 'Print'); ok(!(await page.locator('#print-page').isDisabled()));
    eq(await page.locator('#guide-paper').textContent(), 'Load one A4 sheet, shiny side to the print head.');
    eq(await page.locator('#status').textContent(), '');
    await layout(page, 'ready', W);
    await page.locator('#print-page').click();
    const printed = lastAction(p);
    eq([printed.action, printed.confirmed, printed.warnings_confirmed, printed.config.media], ['print', true, true, 101]);
    ok(await page.locator('#print-review').evaluate(d => !d.open), 'no second confirmation for a page without warnings');
    p.sending(1200, 2400); await settle(page);
    eq(await page.locator('#status').textContent(), 'Sending to printer · 50%'); ok(await page.locator('#transfer-progress').isVisible()); ok(await page.locator('#cancel-printer').isVisible());
    ok(await page.locator('#print-bar').isHidden());
    p.waitingForPage(); await settle(page);
    eq(await page.locator('#outcome-title').textContent(), 'Printing…'); ok(await page.locator('#printing-progress').isVisible());
    ok(await page.locator('#outcome-ok').isDisabled(), 'answers wait until the print has finished');
    await layout(page, 'printing', W);
    p.finishPrint(); await settle(page);
    eq(await page.locator('#outcome-title').textContent(), 'How did it come out?');
    eq(await page.locator('#outcome-choices button').allTextContents(), ['Fine','Stuck','Blank','Squashed']);
    ok(!(await page.locator('#outcome-ok').isDisabled()));
    ok(!(await page.locator('main').textContent()).includes('Data sent'));
    await layout(page, 'how-did-it-come-out', W);
    // "Fine" is one tap: record "visible", then confirm the paper.
    await page.locator('#outcome-ok').click(); await page.waitForFunction(() => document.getElementById('recovery').hidden);
    const after = p.log.filter(e => ['/api/printer/outcome','/api/printer/paper-ready'].includes(e.path)).map(e => [e.path.split('/').pop(), e.body.outcome || e.body.confirmed]);
    eq(after.slice(-2), [['outcome','visible'],['paper-ready',true]]);
    ok(await page.locator('#print-bar').isVisible());

    // ── Stuck keeps its help; Back returns to the answers ──
    await page.locator('#print-page').click(); p.finishPrint(); await settle(page);
    await page.locator('#outcome-stuck').click(); await page.waitForFunction(() => document.getElementById('outcome-title').textContent === 'Free the sheet');
    eq(p.s.last_print.outcome, 'stuck'); eq(p.s.paper_check.status, 'uncertain');
    eq(await page.locator('#paper-ready').textContent(), 'Paper is clear');
    await page.locator('#outcome-back').click(); ok(await page.locator('#outcome-blank').isVisible());
    await page.locator('#outcome-squashed').click(); await page.waitForFunction(() => document.getElementById('outcome-title').textContent === 'Printed squashed');
    await layout(page, 'squashed', W);
    await page.locator('#paper-ready').click(); await page.waitForFunction(() => document.getElementById('recovery').hidden);
    eq(p.s.paper_check, null);

    // ── Adjust: three pictures and one slider; every change applies by itself ──
    await page.locator('#adjust').evaluate(el => el.open = true);
    eq((await applied(page, converts, () => page.locator('.look').first().click())).mode, 'threshold');
    const tone = value => () => page.evaluate(v => { const t = document.getElementById('tone'); t.value = v; t.dispatchEvent(new Event('input')); t.dispatchEvent(new Event('change')); }, value);
    const darker = await applied(page, converts, tone('2')); eq([darker.threshold, darker.brightness], [200, 0.84]);
    const photo = await applied(page, converts, () => page.locator('.look').nth(2).click()); eq([photo.mode, photo.clean_background], ['dither', false]);
    await layout(page, 'adjust', W);
    // A dense photo: plain warning and one fix.
    await applied(page, converts, tone('0'));
    ok(await page.locator('#heavy-note').isVisible(), 'heavy note on a dense dithered page');
    eq((await applied(page, converts, () => page.locator('#heavy-clean').click())).brightness, 1.16);
    await page.locator('#adjust').evaluate(el => el.open = false);

    // ── Several pages: arrows, Print says which page, Fine gets the next one ready ──
    await page.locator('#clear').click(); await page.locator('#dropzone').waitFor({state:'visible'});
    await upload(page, 'three-pages.pdf');
    ok(await page.locator('#page-row').isVisible()); eq(await page.locator('#print-label').textContent(), 'Print page 1 of 3');
    eq((await applied(page, converts, () => page.locator('#page-next').click())).page, 2);
    eq(await page.locator('#print-label').textContent(), 'Print page 2 of 3');
    await page.locator('#print-page').click(); p.finishPrint(); await settle(page);
    await page.locator('#outcome-ok').click(); await page.waitForFunction(() => document.getElementById('print-label').textContent === 'Print page 3 of 3');
    eq(converts.at(-1).settings.page, 3);
    await layout(page, 'pages', W);

    // ── Actual size: a KiCad-style A4 PDF with a 50 × 30 mm board prints at real size ──
    await page.locator('#clear').click(); await page.locator('#dropzone').waitFor({state:'visible'});
    await upload(page, 'board-50x30mm.pdf');
    ok((await page.locator('#size-note').textContent()).startsWith('Fills the page: prints'));
    await page.locator('#adjust').evaluate(el => el.open = true);
    eq((await applied(page, converts, () => page.locator('.sizes').first().locator('.look').nth(1).click())).size, 'actual');
    ok(ACTUAL_TOP.test(await page.locator('#size-note').textContent()), 'actual size reports the commanded size');
    eq([converts.at(-1).settings.across,converts.at(-1).settings.along,converts.at(-1).settings.crop],[1,1,false]);
    ok(await page.locator('input[name=position]').first().evaluate(el => el.closest('fieldset').hidden));
    ok(await page.locator('#layout-choice').isVisible()); ok(await page.locator('#scale-choice').isVisible());
    await layout(page, 'actual-size-top', W);
    eq((await applied(page, converts, () => page.locator('#layout-choice .look').nth(1).click())).layout, 'page');
    ok((await page.locator('#size-note').textContent()).includes('where it is on the PDF page.'));
    eq((await applied(page, converts, () => page.locator('#scale_marks').click())).scale_marks, false);
    ok(!(await page.locator('#size-note').textContent()).includes('Measuring scales'));
    ok(await page.locator('#comparison-tools').isHidden());
    ok(await page.locator('#size-correction').isHidden());
    await layout(page, 'actual-size', W);
    // Scaling remains available separately; its placement controls return.
    await applied(page,converts,()=>page.locator('.sizes').first().locator('.look').first().click());
    ok(await page.locator('input[name=position]').first().evaluate(el => !el.closest('fieldset').hidden));
    ok(await page.locator('#layout-choice').isHidden()); ok(await page.locator('#scale-choice').isHidden());
    // Legacy picture correction is retained for pictures, independently of the PDF path.
    await page.locator('#clear').click();await page.locator('#dropzone').waitFor({state:'visible'});
    await upload(page,'board-50x30mm.png');
    await page.locator('#adjust').evaluate(el => el.open=true);
    await applied(page,converts,()=>page.locator('.sizes').first().locator('.look').nth(1).click());
    // Top of the sheet: same size, different place.
    eq((await applied(page, converts, () => page.locator('.sizes').nth(1).locator('.look').nth(1).click())).position, 'top');
    eq(await page.locator('#size-note').textContent(), 'Prints at actual size: 52 × 32 mm on A4 (standard F11 setting).');
    // The standard F11 setting applies until this printer is measured.
    eq(await page.locator('#size-note').textContent(), 'Prints at actual size: 52 × 32 mm on A4 (standard F11 setting).');
    await page.locator('#adjust').evaluate(el => el.open = false);
    await page.locator('#help-open').click(); await page.locator('#size-correction').evaluate(el => el.open = true);
    eq(await page.locator('#correction-status').textContent(), 'Standard F11 setting: across 95.3%, along 88%. Print the size check sheet to fine-tune it for this printer.');
    ok(await page.locator('#reset-correction').isHidden());
    // Correct from the last page: 52 × 32 mm came out 49 × 33.
    eq(await page.locator('#correction-expected').textContent(), 'Your last page should measure 52 mm across and 32 mm along the paper.');
    await page.locator('#measured-across').fill('49'); await page.locator('#measured-along').fill('33');
    await layout(page, 'size-correction', W);
    const corrected = await applied(page, converts, () => page.locator('#save-correction').click());
    ok(Math.abs(corrected.across - 0.9529 * 49 / 51.5) < 0.005 && Math.abs(corrected.along - 0.88 * 33 / 31.5) < 0.005, `correction ${corrected.across} ${corrected.along}`);
    ok((await page.locator('#correction-status').textContent()).startsWith('Correction for this printer: across 90.'));
    await page.keyboard.press('Escape');
    eq(await page.locator('#size-note').textContent(), 'Prints at actual size: 52 × 32 mm on A4 (corrected for this printer).');
    // The size check sheet: two exact lines, opened at actual size; measured lines refine the correction.
    await page.locator('#help-open').click(); await page.locator('#size-correction').evaluate(el => el.open = true);
    await page.locator('#size-check').click(); await page.waitForFunction(() => document.getElementById('filename').textContent === 'Size check sheet');
    await page.waitForFunction(() => !document.getElementById('settings').disabled && !document.getElementById('prepared').hidden);
    eq([converts.at(-1).settings.size, converts.at(-1).settings.mode], ['actual', 'threshold']);
    eq([converts.at(-1).settings.layout, converts.at(-1).settings.scale_marks], ['page', false], 'the check sheet keeps its own lines in place');
    ok((await page.locator('#size-note').textContent()).includes('where it is on the PDF page.'));
    await layout(page, 'size-check-sheet', W);
    ok(await page.locator('#size-correction').isHidden(),'PDF check sheet uses the PDF scale, independently of picture corrections');
    // Kept on the Pi: still there after the app reloads.
    await page.reload(); await page.waitForFunction(() => document.getElementById('correction-status').textContent !== '');
    ok((await page.locator('#correction-status').textContent()).startsWith('Correction for this printer'));
    await page.locator('#help-open').click(); await page.locator('#size-correction').evaluate(el => el.open = true);
    await page.locator('#reset-correction').click(); await page.waitForFunction(() => document.getElementById('correction-status').textContent.startsWith('Standard F11 setting'));
    await page.keyboard.press('Escape');
    // A correction saved in the browser by 1.4.2 moves onto the Pi once.
    await page.evaluate(() => localStorage.setItem('thermalprep.correction', JSON.stringify({across:0.95, along:0.88})));
    await page.reload(); await page.waitForFunction(() => document.getElementById('correction-status').textContent.startsWith('Correction for this printer'));
    eq(await page.evaluate(() => localStorage.getItem('thermalprep.correction')), null);
    await page.evaluate(() => api('/api/size-correction', JSON.stringify({reset:true}), {'Content-Type':'application/json'}));
    await page.reload(); await settle(page);
    await upload(page, 'board-50x30mm.pdf');
    // After the app reloads, a new document starts as Fill A4, Middle, with the standard correction.
    eq([converts.at(-1).settings.size, converts.at(-1).settings.position, converts.at(-1).settings.along], ['fit', 'middle', 0.88]);
    await page.locator('#adjust').evaluate(el => el.open = true);
    await page.locator('#adjust').evaluate(el => el.open = false);

    // ── A page with quality warnings still needs "print it anyway" (the server requires it) ──
    await page.locator('#clear').click(); await page.locator('#dropzone').waitFor({state:'visible'});
    await upload(page, 'mostly-black.png');
    ok(await page.locator('#warnings').isVisible());
    const before = p.log.filter(e => e.path === '/api/printer/action').length;
    await page.locator('#print-page').click(); ok(await page.locator('#print-review').evaluate(d => d.open));
    ok(await page.locator('#review-print').isDisabled());
    await page.locator('#review-cancel').click(); eq(p.log.filter(e => e.path === '/api/printer/action').length, before, 'Not now sends nothing');
    await page.locator('#print-page').click(); await page.locator('#review-quality').check(); await page.locator('#review-print').click();
    await page.waitForFunction(() => document.getElementById('print-bar').hidden);
    eq([lastAction(p).confirmed, lastAction(p).warnings_confirmed], [true, true]);
    p.finishPrint(); await settle(page); await page.locator('#outcome-ok').click(); await page.waitForFunction(() => document.getElementById('recovery').hidden);

    // ── Paper panel: saved straight away; the chip and guide follow ──
    await page.locator('#paper-open').click(); ok(await page.locator('#paper-panel').isVisible());
    await page.locator('#paper-panel label.choice').nth(1).click(); await page.waitForFunction(() => document.getElementById('paper-status').textContent.startsWith('Set to'));
    eq(p.s.config.media, 103); eq(await page.locator('#paper-chip-label').textContent(), 'Folded pack');
    await layout(page, 'paper-panel', W);
    await page.keyboard.press('Escape'); ok(await page.locator('#paper-panel').isHidden()); ok(await page.locator('#paper-open').evaluate(el => el === document.activeElement));
    eq(await page.locator('#guide-paper').textContent(), 'Check the folded pack can feed freely.');
    await page.locator('#paper-open').click(); await page.locator('#paper-panel label.choice').first().click(); await page.waitForFunction(() => document.getElementById('paper-chip-label').textContent === 'A4 sheets'); await page.keyboard.press('Escape');

    // ── Printer panel, pairing question, driver missing ──
    await page.locator('#printer-open').click(); ok(await page.locator('#printer-panel').isVisible());
    await page.locator('#connect-printer').click(); await page.waitForTimeout(200); eq(lastAction(p).action, 'setup');
    p.s.prompt = {id:'q1', kind:'pin', message:'Enter the PIN shown on the printer'}; p.finish('F11 connected. Load A4 thermal paper, then press Print.'); await settle(page);
    ok(await page.locator('#pairing-question').isVisible()); eq(await page.locator('#status').textContent(), 'Printer connected.');
    await layout(page, 'printer-panel', W);
    await page.locator('#pairing-value').fill('0000'); await page.locator('#pairing-submit').click(); await page.waitForTimeout(200);
    ok(p.log.some(e => e.path === '/api/printer/answer' && e.body.value === '0000'));
    await page.keyboard.press('Escape');
    p.s.driver = {ready:false, message:'Install the F11 driver: run install.sh once.'}; await settle(page);
    eq(await page.locator('#printer-chip-label').textContent(), 'Needs setup'); eq(await page.locator('#print-label').textContent(), 'Set up printer');
    await page.locator('#print-page').click(); ok(await page.locator('#printer-panel').isVisible()); eq(await page.locator('#driver-status').textContent(), 'Install the F11 driver: run install.sh once.');
    await page.keyboard.press('Escape'); p.s.driver = {ready:true, message:'ok'}; await settle(page);

    // ── Help: test page, checks without printing, problem report ──
    await page.locator('#help-open').click(); ok(await page.locator('#help-panel').isVisible());
    await layout(page, 'help', W);
    await page.locator('#print-test').click(); eq([lastAction(p).action, lastAction(p).confirmed], ['test', true]); ok(await page.locator('#help-panel').isHidden());
    p.finishPrint(); await settle(page); await page.locator('#outcome-ok').click(); await page.waitForFunction(() => document.getElementById('recovery').hidden);
    await page.locator('#help-open').click(); await page.locator('#checks').evaluate(el => el.open = true);
    await page.locator('#check-page').click(); await page.waitForTimeout(200); eq(lastAction(p).action, 'check');
    p.finish('Checks passed: one F11 page prepared and Bluetooth connection opened. No print data sent.'); await settle(page);
    eq(await page.locator('#status').textContent(), 'Check passed: the printer and this page are ready. Nothing was printed.');
    eq(await page.locator('#printer-diagnostics').getAttribute('href'), '/api/printer/diagnostics');
    await page.keyboard.press('Escape');

    // ── A failed print: plain words, then the paper question ──
    await page.locator('#print-page').click();
    // This page has warnings, so Print asks first.
    await page.locator('#review-quality').check(); await page.locator('#review-print').click(); await page.waitForTimeout(300);
    eq(lastAction(p).action, 'print');
    p.s.paper_check = {status:'uncertain', task_id:p.s.task.id}; p.s.last_print = {task_id:p.s.task.id, kind:'print', outcome:'unconfirmed'};
    Object.assign(p.s.task, {status:'failed', message:'Bluetooth connection lost. No automatic retry or mid-page resume. Let buffered printing finish, power-cycle the F11, load a fresh sheet and close other printer apps before printing the whole page again.'});
    await settle(page);
    eq(await page.locator('#error').textContent(), 'Bluetooth connection lost.'); eq(await page.locator('#outcome-title').textContent(), 'How did it come out?');
    eq(await page.locator('#outcome-text').textContent(), 'Printing stopped early.');
    await page.locator('#outcome-blank').click(); await page.waitForFunction(() => document.getElementById('outcome-title').textContent === 'Turn the paper over');
    await page.locator('#paper-ready').click(); await page.waitForFunction(() => document.getElementById('recovery').hidden);
    // After a restart with the paper state unknown: one plain question.
    p.s.paper_check = {status:'uncertain', task_id:'recovery'}; p.s.last_print = null; await settle(page);
    eq(await page.locator('#outcome-title').textContent(), 'Check the paper'); ok(await page.locator('#outcome-back').isHidden());
    await page.locator('#paper-ready').click(); await page.waitForFunction(() => document.getElementById('recovery').hidden);
    eq(p.log.filter(e => e.path === '/api/printer/paper-ready').at(-1).body, {task_id:'recovery', confirmed:true});

    // ── Update banner: Restart installs (after confirming, because a document is open) ──
    Object.assign(u.s, {status:'ready', message:'Update available.', available:{version:'1.4.1', notes:'Small fixes.'}});
    await page.evaluate(() => document.dispatchEvent(new Event('preview-state'))); await page.locator('#update-banner').waitFor({state:'visible'});
    eq(await page.locator('#update-banner-text').textContent(), 'An update is available. Restart to apply the update.');
    await layout(page, 'update-banner', W);
    let asked = '';
    page.once('dialog', dialog => { asked = dialog.message(); dialog.dismiss(); });
    await page.locator('#update-now').click(); await page.waitForTimeout(300);
    ok(asked.startsWith('Restarting closes the document'), 'asks before closing the open document');
    ok(!u.log.some(e => e.path === '/api/updates/action' && e.body.action === 'install'), 'declining installs nothing');

    eq(errors, [], errors.join('\n'));
    await context.close();
  }
  console.log(`${checks} browser checks passed at Pi screen sizes (real server for files and preparation; printer and updates simulated).`);
} finally { await browser.close(); server.kill(); }
