const test = require('node:test');
const assert = require('node:assert/strict');
const monitor = require('../../ui/frontend_prototype/snapshot_freshness.js');

test('rereading the WEB cache preserves the expiry deadline even during a pending request', () => {
  const timers = new Map(), warnings = [];
  const win = {
    setTimeout(fn, delay) { timers.set(fn, delay); return fn; },
    clearTimeout(fn) { timers.delete(fn); }
  };
  const freshness = monitor(win, label => warnings.push(label));
  freshness.received({ age_seconds: 25 });
  assert.deepEqual([...timers.values()], [20001]);
  const cached = { age_seconds: 30 };
  freshness.received(cached);
  assert.deepEqual([...timers.values()], [15001]);
  const [expire] = timers.keys();
  expire();
  assert.equal(cached.stale, true);
  assert.deepEqual(warnings, ['TM snapshot stale']);
  assert.equal(timers.size, 0);
});

test('initial unavailability and confirmed disconnection are reported immediately', () => {
  const warnings = [];
  const freshness = monitor(globalThis, label => warnings.push(label));
  freshness.failed(false, false);
  const snapshot = { age_seconds: 1, tm_connected: true };
  freshness.received(snapshot);
  freshness.failed(false, true);
  assert.deepEqual(warnings, ['TM snapshot unavailable', 'TM disconnected']);
  assert.equal(snapshot.stale, true);
  assert.equal(snapshot.tm_connected, false);
});

test('views share downloads, reuse unchanged models and still receive disconnection updates', async () => {
  const delays = [], calls = [];
  const win = {setTimeout(fn, ms) { delays.push(ms); }, clearTimeout() {}};
  const status = monitor(win, assert.fail), schedule = monitor(win, assert.fail);
  const model = {example: 'first'};
  let payload = {snapshot_id: 'one', age_seconds: 0, telescope_model: model};
  const fetcher = async (url, options) => {
    calls.push({url, headers: options.headers});
    return {ok: true, json: async () => ({status: 'success', payload: {...payload}})};
  };
  const [a, b] = await Promise.all([status.load(fetcher), schedule.load(fetcher)]);
  assert.deepEqual(delays, [30000]);
  assert.notEqual(a.payload, b.payload);
  assert.equal(a.payload.telescope_model, b.payload.telescope_model);
  payload = {snapshot_id: 'one', age_seconds: 10, model_unchanged: true, tm_connected: false};
  const cached = await schedule.load(fetcher);
  assert.equal(calls[1].headers['X-Telescope-Snapshot'], 'one');
  assert.equal(cached.payload.telescope_model, model);
  schedule.received(cached.payload);
  assert.equal(cached.payload.stale, true);
  payload = {snapshot_id: 'two', age_seconds: 0, telescope_model: {example: 'second'}};
  const fresh = await status.load(fetcher, true);
  assert.match(calls[2].url, /refresh=1/);
  assert.deepEqual(calls[2].headers, {});
  assert.equal(fresh.payload.telescope_model.example, 'second');
  await schedule.load(fetcher);
  assert.equal(calls[3].headers['X-Telescope-Snapshot'], 'two');
});

test('a slow download counts toward the 45 second stale threshold', async t => {
  let now = 0;
  t.mock.method(Date, 'now', () => now);
  const freshness = monitor(globalThis, assert.fail);
  const response = await freshness.load(async () => ({ok: true, json: async () => {
    now += 18000;
    return {status: 'success', payload: {snapshot_id: 'slow', age_seconds: 28, telescope_model: {}}};
  }}));
  freshness.received(response.payload);
  assert.equal(response.payload.age_seconds, 46);
  assert.equal(response.payload.stale, true);
});
