/* The browser polls WEB more often than WEB polls TM. A failed HTTP request
   does not reset the age of the last good TM snapshot. */
(function () {
  // Status and Executions share one in-memory model per console window.
  const windows = new WeakMap();
  async function download(win, fetcher, manual, cache) {
    const known = manual ? null : cache.model;
    const controller = new AbortController();
    const timeout = win.setTimeout(() => controller.abort(), 30000);
    try {
      const response = await fetcher('/api/web/telescope/model' + (manual ? '?refresh=1' : ''), {
        cache: 'no-store', credentials: 'same-origin', signal: controller.signal,
        headers: known ? {'X-Telescope-Snapshot': known.snapshot_id} : {}
      });
      const started = Date.now();
      const body = await response.json();
      if (!response.ok || body.status !== 'success') return {...body, status: 'error'};
      const data = body.payload;
      if (data?.model_unchanged) {
        if (!known || data.snapshot_id !== known.snapshot_id) {
          cache.model = null;
          throw new Error('Unrecognized telescope snapshot');
        }
        data.telescope_model = known.telescope_model;
      } else if (data?.snapshot_id && data.telescope_model && (manual || cache.model === known)) {
        cache.model = {snapshot_id: data.snapshot_id, telescope_model: data.telescope_model};
      }
      // WEB measured the age before the browser finished downloading the body.
      if (data?.snapshot_id) data.age_seconds += Math.max(0, Date.now() - started) / 1000;
      return body;
    } finally {
      win.clearTimeout(timeout);
    }
  }

  function monitor(win, warn) {
    if (!windows.has(win)) windows.set(win, {model: null, pending: null});
    const cache = windows.get(win);
    async function load(fetcher, manual = false) {
      if (manual) return download(win, fetcher, true, cache);
      if (!cache.pending) {
        cache.pending = download(win, fetcher, false, cache).finally(() => { cache.pending = null; });
      }
      const body = await cache.pending;
      // Each view tracks its own local stale and disconnected flags.
      return body.payload?.snapshot_id ? {...body, payload: {...body.payload}} : body;
    }
    let expiry, snapshot, expiresAt;
    function stop() {
      win.clearTimeout(expiry);
      expiry = undefined;
    }
    function expired() {
      stop();
      snapshot.stale = true;
      warn('TM snapshot stale', 'The last Telescope Manager snapshot in this browser is out of date. Waiting for an update from the Web Server');
    }
    function received(data) {
      stop();
      snapshot = data;
      const limit = data.stale_after_seconds ?? ((data.poll_interval_seconds || 30) + 15);
      const remaining = limit - (data.age_seconds || 0);
      data.stale = !!data.stale || data.tm_connected === false || remaining < 0;
      if (data.stale) return;
      expiresAt = Date.now() + remaining * 1000;
      // Expire even if a manual refresh is still waiting for its response.
      expiry = win.setTimeout(expired, remaining * 1000 + 1);
      expiry?.unref?.();
    }
    function failed(manual, disconnected) {
      if (disconnected) {
        stop();
        if (snapshot) { snapshot.stale = true; snapshot.tm_connected = false; }
        warn('TM disconnected', 'WEB reports that TM is disconnected. Waiting for a fresh TM snapshot.');
      } else if (!snapshot) {
        warn('TM snapshot unavailable', 'The browser could not retrieve the TM snapshot from WEB. Retrying automatically.');
      } else if (!snapshot.stale && Date.now() > expiresAt) {
        expired();
      } else if (manual && !snapshot.stale) {
        warn('Refresh unsuccessful', 'The browser could not refresh the TM snapshot from WEB. Showing the most recent update.');
      }
    }
    return {load, received, failed, stop};
  }
  if (typeof module !== 'undefined' && module.exports) module.exports = monitor;
  else window.DmdSnapshotFreshness = monitor;
})();
