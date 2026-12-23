const test = require('node:test');
const assert = require('node:assert/strict');
const { init, observations, scansFor, completed, historyObservations, historyStatus, rows, scanDetails, timestamp, duration, controlOperation } = require('../../ui/frontend_prototype/schedule.js');
const en = value => ({ _type: 'enum.IntEnum', value });
const dt = value => ({ _type: 'datetime', value });
const now = Date.parse('2026-11-08T15:00:00Z');
const obs = (id, status = 'EMPTY', start = '2026-11-08T16:00:00Z') => ({
  obs_id: id, title: 'Galactic rotation', dsh_id: 'dish003', obs_state: en(status),
  scheduling_block_start: dt(start), scheduling_block_end: dt('2026-11-08T23:00:00Z'),
  estimated_observation_duration: '00:07:30', created: dt('2026-11-08T10:00:00Z'), user_email: 'observer@example.org',
  tgt_idx: 0, tgt_scan: 0, target_configs: [{ tgt_idx: 0 }], targets: [{ tgt_idx: 0, id: 'Galactic longitude 20' }],
  target_scans: [{ tgt_idx: 0, scans: [
    { tgt_idx: 0, freq_scan: 0, scan_iter: 0, status: en('EMPTY'), scan_type: en('LOAD'), dig_id: 'dig001', center_freq: 1420000000, gain: 17, duration: 10 },
    { tgt_idx: 0, freq_scan: 0, scan_iter: 1, status: en('WIP'), scan_type: en('SKY'), dig_id: 'dig001', center_freq: 1420000000, gain: 17, duration: 60 },
  ] }],
});
const model = list => ({ oda: { obs_store: { obs_list: list } } });
const archive = (item, folder = '.') => ({ ...item, id: item.obs_id, filename: item.obs_id + '-obs.json',
  folder, dish: item.dsh_id, state: item.obs_state, started_at: item.scheduling_block_start, revision: '1' });

test('observation last error uses app styling and UTC timestamp above scan progress', () => {
  for (const errorTime of ['2026-11-13T14:57:22+01:00', dt('2026-11-13T13:57:22Z')]) {
    const item = { ...obs('failed', 'ABORTED'), last_error_msg: 'Digitiser dig003: stale samples', last_error_dt: errorTime };
    const html = rows([item], new Set([item.obs_id]));
    assert.match(html, /<h3>Last error<span class="status-last-error-time">2026-11-13 13:57:22 UTC<\/span><\/h3>/);
    assert.match(html, /<span class="error-preview-text">Digitiser dig003: stale samples<\/span>/);
    assert.ok(html.indexOf('schedule-last-error') < html.indexOf('schedule-scan-heading'));
  }
});

test('historical scan details display saved errors with safe multiline content', () => {
  const item = { ...obs('historic'), _history: true, file_key: './historic-obs.json', filename: 'historic-obs.json' };
  const saved = { ...item, last_error_msg: 'Read failed\n<img src=x onerror=alert(1)> & disconnected', last_error_dt: dt('2026-11-13T13:57:22Z') };
  const details = new Map([[item.file_key, { observation: saved }]]);
  const html = rows([item], new Set([item.file_key]), 'history', details);
  assert.match(html, /Read failed\n&lt;img src=x onerror=alert\(1\)&gt; &amp; disconnected/);
  assert.doesNotMatch(html, /<img src=x/);
  assert.ok(html.indexOf('status-last-error-time') < html.indexOf('schedule-scan-heading'));
  saved.last_error_msg = null;
  const cleared = rows([item], new Set([item.file_key]), 'history', details);
  assert.match(cleared, /<div class="status-last-error is-clear">No error reported<\/div>/);
  assert.doesNotMatch(cleared, /status-last-error-time/);
});

test('empty and missing scan records still show the observation error panel', () => {
  const item = obs('empty');
  item.target_scans = [];
  assert.match(scanDetails(item), /<div class="status-last-error is-clear">No error reported<\/div>/);
  assert.doesNotMatch(scanDetails(item), /status-last-error-time/);
  item.last_error_msg = 'Configuration failed before scanning';
  const html = scanDetails(item);
  assert.match(html, /Configuration failed before scanning/);
  assert.doesNotMatch(html, /status-last-error is-clear/);
  assert.ok(html.indexOf('schedule-last-error') < html.indexOf('schedule-no-scans'));
  assert.match(html, /status-last-error-time">—<\/span>/);
});

test('disk history excludes live IDs, deduplicates copies and sorts newest first', () => {
  const queued = obs('queued'), running = obs('running', 'SCANNING'), finished = obs('finished', 'IDLE');
  finished.tgt_idx = 1;
  const old = archive(obs('old', 'IDLE', '2026-11-07T13:00:00Z'));
  const duplicate = { ...archive(finished, 'new-copy'), revision: '2', completed: true };
  const result = historyObservations([archive(queued), archive(running), old, archive(finished), duplicate], model([queued, running, finished]), now);
  assert.deepEqual(result.map(item => item.obs_id), ['finished', 'old']);
  assert.equal(result[0].folder, 'new-copy');
  assert.equal(historyStatus(result[0]), 'COMPLETE');
  assert.equal(historyStatus({ obs_state: 'SCANNING' }), 'INCOMPLETE');
  assert.equal(historyStatus({ obs_state: 'COMPLETE' }), 'COMPLETE');
  assert.equal(historyStatus({ obs_state: 'ABORTED' }), 'ABORTED');
  assert.equal(historyStatus({ error: 'invalid file' }), 'UNAVAILABLE');
});

test('running observations precede the pending queue, ordered by scheduled start', () => {
  const list = observations(model([
    obs('later'), obs('earlier', 'IDLE', '2026-11-08T15:30:00Z'),
    obs('scanning', 'SCANNING'), obs('configuring', 'CONFIGURING', '2026-11-08T14:00:00Z'),
    obs('aborted', 'ABORTED'), obs('fault', 'FAULT'),
  ]), now);
  assert.deepEqual(list.map(item => item.obs_id), ['configuring', 'scanning', 'earlier', 'aborted', 'later']);
});

test('completed observations retained in the model are excluded from the live queue', () => {
  const byCursor = obs('cursor', 'IDLE'); byCursor.tgt_idx = 1;
  const byScans = obs('scans', 'IDLE');
  byScans.target_scans[0].scans.forEach(scan => { scan.status = en('COMPLETE'); });
  const expired = obs('expired'); expired.scheduling_block_end = dt('2026-11-08T14:00:00Z');
  const running = obs('still-running', 'SCANNING'); running.scheduling_block_end = expired.scheduling_block_end;
  const unprepared = obs('not-prepared'); unprepared.target_scans = [];
  assert.ok(completed(byCursor)); assert.ok(completed(byScans));
  assert.deepEqual(observations(model([byCursor, byScans, expired, running, unprepared]), now).map(item => item.obs_id), ['still-running', 'not-prepared']);
  assert.match(scanDetails(unprepared), /TM has not prepared the scan list/);
});

test('missing queue is distinguished from an empty queue and numeric enum values are supported', () => {
  assert.equal(observations({}, now), null);
  assert.deepEqual(observations(model([]), now), []);
  const item = obs('numeric'); item.obs_state = en(5); item.target_scans[0].scans[0].status = en(3);
  assert.equal(observations(model([item]), now).length, 1);
  assert.match(scanDetails(item), />COMPLETE</);
  assert.match(rows([item], new Set()), />SCANNING</);
});

test('observation attributes match the queue sheet and unsafe text is escaped', () => {
  const item = obs('obs-<script>'); item.title = '<img src=x onerror=alert(1)>'; item.user_email = 'a&b@example.org';
  const html = rows([item], new Set([item.obs_id]));
  for (const text of ['dish003', '00:07:30', '2026-11-08 16:00:00', '2026-11-08 23:00:00', '2026-11-08 10:00:00', 'a&amp;b@example.org']) assert.ok(html.includes(text));
  assert.match(html, /aria-expanded="true"/);
  assert.match(html, /obs-&lt;script&gt;/);
  assert.doesNotMatch(html, /<script>|<img /);
});

test('expanded scans retain individual statuses, tuning, sample times and current scan', () => {
  const item = obs('obs001', 'SCANNING'); item.tgt_scan = 1;
  item.target_scans[0].scans[0].status = en('COMPLETE');
  item.target_scans[0].scans[1].read_start = dt('2026-11-08T15:00:02Z');
  assert.deepEqual(scansFor(item).map(scan => scan.current), [false, true]);
  const html = scanDetails(item);
  assert.match(html, /<progress class="schedule-scan-progress" value="1" max="2"/);
  assert.match(html, /aria-valuetext="1 of 2 scans complete"/);
  for (const text of ['1 of 2 complete', 'Galactic longitude 20', '>LOAD<', '>SKY<', '>COMPLETE<', '>WIP<', '1420.000', 'dig001', '2026-11-08 15:00:02', '>Current<']) assert.ok(html.includes(text), text);
  assert.equal(timestamp(null), '—'); assert.equal(timestamp('invalid'), '—');
  assert.equal(timestamp(dt('2026-11-08T16:00:00+01:00')), '2026-11-08 15:00:00');
  assert.equal(duration(450), '00:07:30'); assert.equal(duration(90000), '25:00:00');
  item.target_scans[0].scans[1].status = en('COMPLETE');
  assert.match(scanDetails(item), /schedule-scan-progress" value="2" max="2"/);
  item.target_scans[0].scans.forEach(scan => { scan.status = en('WIP'); });
  assert.match(scanDetails(item), /schedule-scan-progress" value="0" max="2"/);
  item.target_scans = [];
  assert.doesNotMatch(scanDetails(item), /<progress/);
});


test('only completed scans offer SPR downloads with encoded archive and profile context', () => {
  const item = obs('live001', 'SCANNING');
  item.target_scans[0].scans[0].status = en('COMPLETE');
  const live = scanDetails(item, { profile: 'rotation' });
  assert.equal((live.match(/class="zk-icon-btn schedule-scan-download"/g) || []).length, 1);
  assert.match(live, /\/api\/web\/observations\/live001\/scans\/0\/0\/0\/spr\?profile=rotation/);
  assert.match(live, /aria-label="Download SPR CSV for scan 0 \/ 0 \/ 0"/);
  const historic = scanDetails(item, { filename: 'saved-file-obs.json', folder: '2026/November', profile: 'local' });
  assert.match(historic, /data-scan-signal="[^"]*saved-file\/scans\/0\/0\/0\/signal/);
  assert.match(historic, /saved-file\/scans\/0\/0\/0\/spr\?folder=2026%2FNovember&amp;profile=local/);
  item.target_scans[0].scans[0].status = en('ABORTED');
  assert.doesNotMatch(scanDetails(item), /schedule-scan-download/);
});

class Element {
  constructor() { this.listeners = {}; this.innerHTML = ''; this.textContent = ''; this.scrollTop = 0; this.scrollLeft = 0; this.disabled = false; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  querySelectorAll() { return []; }
  removeAttribute(name) { delete this[name]; }
  showModal() { this.open = true; }
  close() { this.open = false; this.listeners.close?.(); }
}
function harness({ history = true } = {}) {
  const elements = new Map(), calls = [], events = {};
  const get = id => { if (!history && id.startsWith('schedule-history-')) return null; if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); };
  const h = { get: id => get('schedule-' + id), calls, events, error: null, historyError: null,
    profile: 'rotation', entries: [], saved: new Map(),
    data: { telescope_model: model([obs('obs001', 'SCANNING')]), profile: 'rotation', snapshot_at: '2026-11-08T15:00:00Z' } };
  h.downloaded = []; h.blobs = new Map();
  h.controller = init({ getElementById: get, body: { appendChild() {} }, createElement() {
    return { click() { h.downloaded.push({ filename: this.download, blob: h.blobs.get(this.href) }); }, remove() {} };
  } }, {
    DmdOst: {revealBooking(id) {h.revealedBooking=id;}},
    URL: { createObjectURL(blob) { h.blobs.set('blob:test', blob); return 'blob:test'; }, revokeObjectURL(url) { h.blobs.delete(url); } },
    setTimeout(fn, delay) { return setTimeout(fn, delay === 1000 ? 0 : delay); }, clearTimeout,
    setInterval(fn) { h.poll = fn; return 1; }, clearInterval() { h.cleared = true; },
    addEventListener(name, fn) { events[name] = fn; },
  }, async (url, options) => {
    calls.push({ url, options });
    if (url.startsWith('/api/observation-control/')) return h.controlResponse || { ok: true, json: async () => ({status: 'success', message: 'Actions scheduled'}) };
    if (url.includes('/spr?')) return h.spectrum;
    if (url.includes('/signal?')) return h.signal;
    if (url === '/api/web/profile') return { ok: true, json: async () => ({ status: 'success', payload: { profile: h.profile, scan_store_dir: '~/samples/' + h.profile } }) };
    if (url === '/api/web/observations') {
      if (h.historyError) throw new Error(h.historyError);
      return { ok: true, json: async () => ({ status: 'success', payload: { observations: h.entries } }) };
    }
    if (url.startsWith('/api/web/observations/')) {
      if (h.pendingDetail) return h.pendingDetail;
      const saved = h.saved.get(url);
      return { ok: !!saved, json: async () => saved ? { status: 'success', payload: { observation: saved } } : { status: 'error', message: 'File unavailable' } };
    }
    if (h.error) throw new Error(h.error);
    return { ok: true, json: async () => ({ status: 'success', payload: h.data }) };
  });
  h.toggle = id => h.get('observations').listeners.click({ target: { closest: selector => ['[data-schedule-control]', '[data-scan-download]', '[data-scan-signal]'].includes(selector) ? null : ({ dataset: { scheduleObservation: id } }) } });
  h.toggleHistory = key => h.get('history-observations').listeners.click({ target: { closest: selector => ['[data-history-retry]', '[data-scan-download]', '[data-scan-signal]'].includes(selector) ? null : ({ dataset: { scheduleObservation: key } }) } });
  return h;
}

test('expansion survives polling and scroll position is retained as scan status changes', async () => {
  const h = harness(); await new Promise(setImmediate);
  assert.equal(h.calls[0].url, '/api/web/telescope/model');
  assert.equal(h.calls[0].options.credentials, 'same-origin');
  h.toggle('obs001');
  h.get('scroll').scrollTop = 160; h.get('scroll').scrollLeft = 200;
  h.data.telescope_model.oda.obs_store.obs_list[0].target_scans[0].scans[0].status = en('COMPLETE');
  await h.controller.refresh();
  assert.ok(h.controller.state.expanded.has('obs001'));
  assert.match(h.get('observations').innerHTML, /1 of 2 complete/);
  assert.equal(h.get('scroll').scrollTop, 160); assert.equal(h.get('scroll').scrollLeft, 200);
  h.toggle('obs001'); assert.doesNotMatch(h.get('observations').innerHTML, /schedule-expanded/);
});

test('scheduled executions display the booking name, definition title and direct Schedule link',async()=>{
  const h=harness();await new Promise(setImmediate);
  const item=h.data.telescope_model.oda.obs_store.obs_list[0];
  item.booking_id='a'.repeat(32);item.booking_title='fdfdf';
  item.obs_id='OST-2026-12-20T190000Z-dish001-aaaaaaaa';
  await h.controller.refresh();
  const html=h.get('observations').innerHTML;
  assert.match(html,/>fdfdf<\/span>/);
  assert.match(html,/Definition: Galactic rotation/);
  assert.match(html,/View in Schedule/);
  assert.ok(html.includes(`data-schedule-booking="${item.booking_id}"`));
  assert.match(html,/class="zk-icon-btn schedule-booking-icon"/);
  assert.match(html,/<use href="#i-calendar"/);
  assert.doesNotMatch(html,/>View in Schedule<\/a>/);
  let prevented=false;
  await h.get('observations').listeners.click({preventDefault(){prevented=true;},target:{closest:selector=>
    selector==='[data-schedule-booking]'?{dataset:{scheduleBooking:item.booking_id}}:null}});
  assert.equal(prevented,true);assert.equal(h.revealedBooking,item.booking_id);
  assert.equal(h.controller.state.expanded.size,0);
  const legacy={...item,obs_id:'OST-'+'b'.repeat(32),booking_id:undefined,booking_title:undefined,obs_state:en('EMPTY'),target_scans:[]};
  const legacyHtml=rows([legacy],new Set(),'live',new Map(),null,{controls:{}});
  assert.match(legacyHtml,/data-schedule-booking="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"/);
  assert.doesNotMatch(legacyHtml,/data-schedule-control="delete"/);
});

test('outages label retained rows as stale and finished rows disappear on the next snapshot', async (t) => {
  let now = Date.now();
  t.mock.method(Date, 'now', () => now);
  const h = harness(); await new Promise(setImmediate);
  assert.equal(h.get('connection').hidden, true);
  assert.equal(h.get('freshness').className, 'zk-muted');
  h.toggle('obs001'); h.error = 'signal is aborted without reason';
  now += 45000;
  await h.controller.refresh();
  assert.equal(h.get('connection').hidden, true);
  assert.equal(h.controller.state.data.stale, false);
  now += 1;
  await h.controller.refresh();
  assert.equal(h.controller.state.data.stale, true);
  assert.equal(h.get('freshness').textContent, 'The last Telescope Manager snapshot in this browser is out of date. Waiting for an update from the Web Server');
  assert.doesNotMatch(h.get('freshness').textContent, /signal|abort/i);
  assert.equal(h.get('connection').hidden, false);
  assert.match(h.get('freshness').className, /zk-chip is-warn/);
  assert.match(h.get('observations').innerHTML, /obs001/);
  h.error = null; h.data.stale = false;
  h.data.telescope_model.oda.obs_store.obs_list[0].tgt_idx = 1;
  await h.controller.refresh();
  assert.equal(h.get('count').textContent, '0');
  assert.equal(h.get('connection').hidden, true);
  assert.equal(h.get('freshness').className, 'zk-muted');
  assert.match(h.get('observations').innerHTML, /No observations are queued or running/);
  assert.equal(h.controller.state.expanded.size, 0);
  h.events.pagehide(); const count = h.calls.length; await h.controller.refresh();
  assert.equal(h.calls.length, count); assert.ok(h.cleared);
});

test('historic scans load only on expansion, use the selected profile and work without TM', async () => {
  const h = harness(); await new Promise(setImmediate);
  h.error = 'TM disconnected'; await h.controller.refresh();
  const saved = obs('saved001', 'READY');
  saved.target_scans[0].scans.forEach(scan => { scan.status = en('COMPLETE'); });
  h.entries = [{ ...archive(saved, '2026/November'), completed: true }];
  h.saved.set('/api/web/observations/saved001?folder=2026%2FNovember', { ...saved, _type: 'ObsModel' });
  await h.controller.refreshHistory(true);
  assert.equal(h.get('history-count').textContent, '1');
  assert.match(h.get('history-observations').innerHTML, />COMPLETE</);
  assert.equal(h.calls.filter(call => call.url.startsWith('/api/web/observations/')).length, 0);
  h.toggleHistory('2026/November/saved001-obs.json');
  await new Promise(setImmediate);
  const html = h.get('history-observations').innerHTML;
  assert.match(html, /2 of 2 complete/);
  assert.doesNotMatch(html, />Current</);
  assert.equal(h.calls.at(-1).options.headers['X-Config-Profile'], 'rotation');
  const calls = h.calls.length;
  h.toggleHistory('2026/November/saved001-obs.json'); h.toggleHistory('2026/November/saved001-obs.json');
  await new Promise(setImmediate);
  assert.equal(h.calls.length, calls);
});

test('disk outages retain the previous catalogue and changed file revisions reload expanded scans', async () => {
  const h = harness(); await new Promise(setImmediate);
  const saved = { ...obs('saved001', 'ABORTED'), _type: 'ObsModel' };
  h.entries = [archive(saved)]; h.saved.set('/api/web/observations/saved001?folder=.', saved);
  await h.controller.refreshHistory(true); h.toggleHistory('./saved001-obs.json'); await new Promise(setImmediate);
  h.get('history-scroll').scrollTop = 140;
  h.historyError = 'Disk unavailable'; await h.controller.refreshHistory(true);
  assert.match(h.get('history-freshness').textContent, /Showing the last disk catalogue/);
  assert.match(h.get('history-observations').innerHTML, /saved001/);
  h.historyError = null; h.entries[0].revision = '2';
  saved.target_scans[0].scans[0].status = en('COMPLETE');
  await h.controller.refreshHistory(true); await new Promise(setImmediate);
  assert.match(h.get('history-observations').innerHTML, /1 of 2 complete/);
  assert.equal(h.get('history-scroll').scrollTop, 140);
  assert.equal(h.calls.filter(call => call.url.startsWith('/api/web/observations/')).length, 2);
});

test('a late scan response from an old archive profile cannot populate the new history', async () => {
  const h = harness(); await new Promise(setImmediate);
  h.entries = [archive(obs('saved001'))]; await h.controller.refreshHistory(true);
  let resolve;
  h.pendingDetail = new Promise(done => { resolve = done; });
  h.toggleHistory('./saved001-obs.json');
  h.profile = 'other'; await h.controller.refreshHistory(true);
  resolve({ ok: true, json: async () => ({ status: 'success', payload: { observation: { ...obs('saved001'), _type: 'ObsModel', title: 'OLD PROFILE' } } }) });
  await new Promise(setImmediate);
  assert.equal(h.controller.state.history.profile, 'other');
  assert.equal(h.controller.state.history.details.size, 0);
  assert.equal(h.controller.state.history.expanded.size, 0);
  assert.doesNotMatch(h.get('history-observations').innerHTML, /OLD PROFILE/);
});

test('download saves validated CSV bytes under the original filename', async () => {
  const h = harness(); await new Promise(setImmediate);
  h.spectrum = { ok: true, headers: new Headers({ 'Content-Type': 'text/csv; charset=utf-8',
    'Content-Disposition': 'attachment; filename="recorded-scan-spr.csv"' }), blob: async () => new Blob(['1,2\n3,4\n']) };
  const button = { dataset: { scanDownload: '/api/web/observations/obs001/scans/0/0/0/spr?profile=rotation' } };
  await h.controller.downloadScan(button, true);
  assert.equal(h.downloaded[0].filename, 'recorded-scan-spr.csv');
  assert.equal(await h.downloaded[0].blob.text(), '1,2\n3,4\n');
  assert.match(h.get('history-download-result').textContent, /Downloaded recorded-scan-spr.csv/);
  assert.equal(button.disabled, false);
});

test('missing files and JSON replies produce an inline error and never a JSON download', async () => {
  const h = harness(); await new Promise(setImmediate);
  for (const ok of [false, true]) {
    h.spectrum = { ok, headers: new Headers({ 'Content-Type': 'application/json' }),
      json: async () => ({ status: 'error', message: 'The scan spectrum CSV was not found in this archive' }) };
    await h.controller.downloadScan({ dataset: { scanDownload: '/api/web/observations/obs001/scans/0/0/0/spr?profile=rotation' } }, true);
    assert.match(h.get('history-download-result').textContent, /SPR download failed: The scan spectrum CSV was not found/);
    assert.equal(h.downloaded.length, 0);
  }
});


test('completed scans have a Signal column before SPR and PNG preview uses the original filename', async () => {
  const item = obs('obs001', 'SCANNING');
  item.target_scans[0].scans[0].status = en('COMPLETE');
  const html = scanDetails(item, { profile: 'rotation' });
  assert.match(html, />Signal<\/th><th[^>]*>SPR/);
  assert.equal((html.match(/data-scan-signal=/g) || []).length, 1);
  const h = harness(); await new Promise(setImmediate);
  const blob = new Blob(['png']);
  h.signal = { ok: true, headers: new Headers({ 'Content-Type': 'image/png',
    'Content-Disposition': 'attachment; filename="recorded-sigfig.png"' }), blob: async () => blob };
  await h.controller.previewSignal({ dataset: { scanSignal: '/api/web/observations/obs001/scans/0/0/0/signal?profile=rotation', scanLabel: 'obs001 · 0 / 0 / 0' } });
  assert.equal(h.get('signal-dialog').open, true);
  assert.equal(h.get('signal-image').hidden, false);
  assert.equal(h.get('signal-download').download, 'recorded-sigfig.png');
  assert.equal(h.blobs.get(h.get('signal-download').href), blob);
  h.get('signal-close').listeners.click();
  assert.equal(h.blobs.size, 0);
  assert.equal(h.get('signal-image').src, undefined);
});

test('missing signal PNG shows an error with no download link', async () => {
  const h = harness(); await new Promise(setImmediate);
  h.signal = { ok: false, headers: new Headers(), json: async () => ({ message: 'The scan signal PNG was not found in this archive' }) };
  await h.controller.previewSignal({ dataset: { scanSignal: '/api/web/observations/obs001/scans/0/0/0/signal?profile=rotation' } });
  assert.match(h.get('signal-message').textContent, /not found/);
  assert.equal(h.get('signal-download').hidden, true);
  assert.equal(h.blobs.size, 0);
});


test('closing a signal preview discards a late response and allows reopening', async () => {
  const h = harness(); await new Promise(setImmediate);
  let resolve;
  h.signal = new Promise(done => { resolve = done; });
  const button = { dataset: { scanSignal: '/api/web/observations/obs001/scans/0/0/0/signal?profile=rotation' } };
  const pending = h.controller.previewSignal(button);
  h.get('signal-close').listeners.click();
  resolve({ ok: true, headers: new Headers({ 'Content-Type': 'image/png' }), blob: async () => new Blob(['png']) });
  await pending;
  assert.equal(h.get('signal-dialog').open, false);
  assert.equal(h.blobs.size, 0);
  assert.equal(h.get('signal-download').hidden, true);
  h.signal = { ok: true, headers: new Headers({ 'Content-Type': 'image/png' }), blob: async () => new Blob(['png']) };
  await h.controller.previewSignal(button);
  assert.equal(h.get('signal-dialog').open, true);
  assert.equal(h.get('signal-image').hidden, false);
  h.get('signal-close').listeners.click();
});


test('Schedule without historic pane only polls live snapshots', async () => {
  const h = harness({ history: false }); await new Promise(setImmediate);
  assert.ok(h.calls.some(call => call.url === '/api/web/telescope/model'));
  assert.ok(!h.calls.some(call => call.url === '/api/web/observations' || call.url === '/api/web/profile'));
  await h.controller.refreshHistory(true);
  assert.ok(!h.calls.some(call => call.url === '/api/web/observations'));
});


test('schedule controls follow authoritative state and scheduling deadline', () => {
  const queued = obs('queued'); queued.target_scans[0].scans.forEach(scan => { scan.status = en('EMPTY'); });
  assert.equal(controlOperation(queued, now), 'delete');
  queued.obs_state = en('IDLE'); assert.equal(controlOperation(queued, now), 'delete');
  queued.target_scans[0].scans[0].tgt_acq_dt = dt('2026-11-08T14:00:00Z');
  assert.equal(controlOperation(queued, now), null);
  for (const state of ['CONFIGURING', 'READY', 'SCANNING']) assert.equal(controlOperation(obs('active', state), now), 'abort');
  const aborted = obs('aborted', 'ABORTED'); aborted.tgt_idx = 100;
  assert.equal(controlOperation(aborted, now), 'restart');
  assert.equal(observations(model([aborted]), now).length, 1);
  assert.equal(controlOperation(aborted, Date.parse('2026-11-09T00:00:00Z')), null);
  assert.deepEqual(observations(model([aborted]), Date.parse('2026-11-09T00:00:00Z')), []);
  aborted.scheduling_block_end = null;
  assert.equal(controlOperation(aborted, now), null);
});

test('abort is submitted once and stays pending until TM confirms the state', async () => {
  const h = harness(); await new Promise(setImmediate);
  const first = h.controller.controlObservation('obs001', 'abort');
  await h.controller.controlObservation('obs001', 'abort'); await first;
  const posts = h.calls.filter(call => call.url.startsWith('/api/observation-control/'));
  assert.equal(posts.length, 1);
  assert.deepEqual(JSON.parse(posts[0].options.body), {operation: 'abort'});
  assert.equal(posts[0].options.credentials, 'same-origin');
  assert.equal(h.controller.state.pendingControls.size, 1);
  const item = h.data.telescope_model.oda.obs_store.obs_list[0];
  item.obs_state = en('ABORTED'); item.scheduling_block_end = dt(new Date(Date.now()+3600000).toISOString());
  await h.controller.refresh();
  assert.equal(h.controller.state.pendingControls.size, 0);
  assert.match(h.get('observations').innerHTML, /Restart/);
  assert.equal(h.controller.state.expanded.size, 0);
});

test('stale snapshots cannot submit controls and rejected commands are not retried', async () => {
  const h = harness(); await new Promise(setImmediate);
  h.data.stale = true; await h.controller.controlObservation('obs001', 'abort');
  assert.equal(h.calls.filter(call => call.options?.method === 'POST').length, 0);
  h.data.stale = false;
  h.controlResponse = {ok:false, json:async()=>({status:'error',message:'Only an executing observation can be aborted'})};
  await h.controller.controlObservation('obs001', 'abort'); await h.controller.refresh();
  assert.equal(h.calls.filter(call => call.options?.method === 'POST').length, 1);
  assert.equal(h.controller.state.pendingControls.size, 0);
  assert.match(h.get('action-result').textContent, /Only an executing/);
});


test('Refresh button explicitly requests a new TM snapshot; automatic refresh reads the cache', async () => {
  const h = harness(); await new Promise(setImmediate);
  h.get('refresh').listeners.click();
  assert.equal(h.get('refresh').disabled, true);
  await new Promise(setImmediate);
  assert.equal(h.get('refresh').disabled, false);
  assert.equal(h.calls.filter(call => call.url === '/api/web/telescope/model?refresh=1').length, 1);
  await h.controller.refresh();
  assert.equal(h.calls.at(-1).url, '/api/web/telescope/model');
});

test('unfinished and aborted scans retain disabled grey Signal icons', () => {
  const item = obs('obs001');
  item.target_scans[0].scans.push({ ...item.target_scans[0].scans[1], scan_iter: 2, status: en('ABORTED') });
  const html = scanDetails(item, { profile: 'local' });
  assert.equal((html.match(/schedule-scan-signal" disabled/g) || []).length, 3);
  assert.doesNotMatch(html, /data-scan-signal=/);
});

test('missing completed PNG offers explicit generation and polls until the saved PNG is ready', async () => {
  const h = harness(); await new Promise(setImmediate);
  const button = { dataset: { scanSignal: '/api/web/observations/obs001/scans/0/0/0/signal?profile=local' } };
  h.signal = { ok: false, status: 404, headers: new Headers(),
    json: async () => ({ code: 'generation_available', message: 'Generate from saved spectra?' }) };
  await h.controller.previewSignal(button);
  assert.equal(h.get('signal-generate').hidden, false);
  assert.equal(h.calls.filter(call => call.options?.method === 'POST').length, 0);
  let responses = 0;
  Object.defineProperty(h, 'signal', { get() {
    if (responses++ === 0) return { ok: true, status: 202 };
    return { ok: true, status: 200, headers: new Headers({ 'Content-Type': 'image/png' }), blob: async () => new Blob(['png']) };
  } });
  await h.get('signal-generate').listeners.click();
  // Click handler launches the shared preview asynchronously.
  await new Promise(resolve => setTimeout(resolve, 20));
  const requests = h.calls.filter(call => call.url.includes('/signal?'));
  assert.equal(requests[1].options.method, 'POST');
  assert.equal(requests[2].options.method, undefined);
  assert.equal(h.get('signal-image').hidden, false);
  assert.equal(h.get('signal-download').hidden, false);
});

test('Results scan Signal URL retains the chosen processing profile', () => {
  const item = obs('obs001'); item.target_scans[0].scans[0].status = en('COMPLETE');
  const html = scanDetails(item, { directory: '/samples/local', profile: 'rotation' });
  assert.match(html, /\/api\/opt\/observations\/obs001\/scans\/0\/0\/0\/signal\?profile=rotation&amp;directory=%2Fsamples%2Flocal/);
});
