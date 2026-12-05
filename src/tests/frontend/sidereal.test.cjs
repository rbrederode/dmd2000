const test = require('node:test');
const assert = require('node:assert/strict');
const {getLocalMeanSiderealHours, formatHours, init} = require('../../ui/frontend_prototype/sidereal.js');

test('local mean sidereal time agrees with independent Astropy/IAU2006 UT1 references', () => {
  // Generated with astropy Time(scale='ut1').sidereal_time('mean', model='IAU2006').
  // UTC is intentionally used as UT1 here, isolating algorithm accuracy from DUT1.
  for (const [date, longitude, expected] of [
    ['2000-01-01T12:00:00Z', 0, 18.697374828693153],
    ['2026-11-15T12:00:00Z', -2.305485, 15.485602990285777],
    ['2026-06-15T23:59:59Z', 151.2093, 3.6988951920174022],
    ['1990-01-01T00:00:00Z', -180, 18.69224190633937]
  ]) {
    const actual = getLocalMeanSiderealHours(Date.parse(date), longitude);
    assert.ok(Math.abs(actual - expected) * 3600 < .1, `${date}: ${actual}`);
  }
  assert.equal(getLocalMeanSiderealHours(Date.parse('2026-11-15T13:00:00+01:00'), -2.305485),
    getLocalMeanSiderealHours(Date.parse('2026-11-15T12:00:00Z'), -2.305485));
});

test('formatting wraps at midnight and unavailable coordinates never imply Greenwich', () => {
  assert.equal(formatHours(24), '00:00:00');
  assert.equal(formatHours(25.5), '01:30:00');
  assert.equal(formatHours(null), '—');
  for (const longitude of [null, undefined, NaN, Infinity, 181, -181, '0']) {
    assert.equal(getLocalMeanSiderealHours(0, longitude), null);
  }
});

test('header reads the saved location without TM, ticks locally and recovers from suspended tabs', async () => {
  const clock = {}, localClock = {}, utcClock = {};
  const docEvents = {}, winEvents = {};
  let now = Date.parse('2026-11-15T12:00:00Z'), tick, stopped = 0, requests = 0;
  const doc = {getElementById: id => id === 'observatory-lst' ? clock : id === 'browser-local-time' ? localClock : utcClock, addEventListener: (name, callback) => docEvents[name] = callback};
  const win = {Date: {now: () => now}, setInterval(callback, ms) {if (ms === 1000) tick = callback; else assert.equal(ms, 60000); return ms;},
    clearInterval() {stopped++;}, setTimeout, clearTimeout, addEventListener: (name, callback) => winEvents[name] = callback,
    async fetch(url, options) {
      assert.equal(url, '/api/web/telescope/config'); assert.equal(options.cache, 'no-store'); requests++;
      return {ok:true, json:async()=>({status:'success',payload:{config:{name:'Reference Observatory',longitude:-2.305485}}})};
    }};
  const controller = init(doc, win);
  assert.equal(clock.textContent, 'LST —');
  assert.equal(utcClock.textContent, 'UTC 12:00:00');
  const local = new Date(now);
  assert.equal(localClock.textContent, 'Local ' + [local.getHours(),local.getMinutes(),local.getSeconds()].map(value=>String(value).padStart(2,'0')).join(':'));
  await controller.ready;
  assert.equal(clock.textContent, 'LST 15:29:08');
  assert.match(clock.title, /Reference Observatory.*-2.305485°.*mean sidereal/);
  now += 600000; // Timer throttling/sleep: calculate the current time, do not increment.
  tick();
  assert.equal(requests,1, 'Clock ticks must not fetch configuration each second');
  assert.equal(utcClock.textContent, 'UTC 12:10:00');
  assert.equal(clock.textContent, 'LST ' + formatHours(getLocalMeanSiderealHours(now, -2.305485)));
  now += 3600000;
  docEvents.visibilitychange();
  assert.equal(clock.textContent, 'LST ' + formatHours(getLocalMeanSiderealHours(now, -2.305485)));
  controller.setConfig({name:'East site', longitude:15});
  assert.match(clock.title, /East site/);
  assert.equal(clock.textContent, 'LST ' + formatHours(getLocalMeanSiderealHours(now, 15)));
  now += 60000; winEvents.pageshow();
  assert.equal(clock.textContent, 'LST ' + formatHours(getLocalMeanSiderealHours(now, 15)));
  controller.setConfig({longitude:null});
  assert.equal(clock.textContent, 'LST —');
  controller.stop(); assert.equal(stopped, 2);
});

function harness(fetch) {
  const clock = {}, timers = new Map();
  const doc = {getElementById:id=>id==='observatory-lst'?clock:null,addEventListener(){}};
  const win = {Date:{now:()=>Date.parse('2026-11-15T12:00:00Z')}, fetch, setTimeout, clearTimeout,
    setInterval(fn, ms) {timers.set(ms,fn); return ms;}, clearInterval(ms) {timers.delete(ms);},addEventListener(){}};
  return {clock,timers,controller:init(doc,win)};
}

test('missing longitude shows a dash; periodic reads recover and failed reads retain the last location',async()=>{
  let config={longitude:null}, offline=false;
  const h=harness(async()=> {
    if(offline)throw new Error('WEB unavailable');
    return {ok:true,json:async()=>({status:'success',payload:{config}})};
  });
  await h.controller.ready;
  assert.equal(h.clock.textContent,'LST —');
  assert.match(h.clock.title,/configure an observatory longitude/);
  config={name:'Observatory',longitude:-2.305485};
  await h.timers.get(60000)();
  assert.equal(h.clock.textContent,'LST 15:29:08');
  offline=true;await h.controller.refreshConfig();
  assert.equal(h.clock.textContent,'LST 15:29:08');
  assert.match(h.clock.title,/Using the last loaded location/);
  offline=false;config={longitude:0};await h.controller.refreshConfig();
  assert.doesNotMatch(h.clock.title,/Could not read/);
  assert.notEqual(h.clock.textContent,'LST —');
  config={longitude:null};await h.controller.refreshConfig();
  assert.equal(h.clock.textContent,'LST —');
  h.controller.stop();
});

test('a delayed configuration read cannot replace a location just saved in the editor',async()=>{
  let resolve;
  const h=harness(()=>new Promise(done=>resolve=done));
  h.controller.setConfig({name:'Just saved',longitude:15});
  resolve({ok:true,json:async()=>({status:'success',payload:{config:{name:'Old location',longitude:0}}})});
  await h.controller.ready;
  assert.match(h.clock.title,/Just saved/);
  assert.equal(h.clock.textContent,'LST '+formatHours(getLocalMeanSiderealHours(Date.parse('2026-11-15T12:00:00Z'),15)));
  h.controller.stop();
});

test('configuration read failures keep local and UTC clocks independent and report the missing LST source',async()=>{
  for(const fetch of [async()=>{throw new Error('offline');},async()=>({ok:false,json:async()=>({status:'error'})})]) {
    const h=harness(fetch);await h.controller.ready;
    assert.equal(h.clock.textContent,'LST —');
    assert.match(h.clock.title,/Could not read Telescope configuration from WEB/);
    h.controller.stop();
  }
});
