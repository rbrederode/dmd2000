/* Local clocks use WEB's saved observatory location, independently of TM. */
(function () {
  function getLocalMeanSiderealHours(milliseconds, longitude) {
    if (!Number.isFinite(milliseconds) || !Number.isFinite(longitude) || Math.abs(longitude) > 180) return null;
    // USNO's approximate GMST formula, using UTC as an approximation to UT1/TT:
    // https://aa.usno.navy.mil/faq/GAST
    const jd = milliseconds / 86400000 + 2440587.5;
    const midnight = Math.floor(jd - .5) + .5;
    const days = midnight - 2451545;
    const hours = (jd - midnight) * 24;
    const centuries = (jd - 2451545) / 36525;
    const gmst = 6.697375 + .065709824279 * days + 1.0027379 * hours + .0000258 * centuries * centuries;
    const local = gmst + longitude / 15;
    return ((local % 24) + 24) % 24;
  }

  function formatHours(hours) {
    if (hours === null || !Number.isFinite(hours)) return '—';
    const seconds = Math.floor((((hours % 24) + 24) % 24) * 3600);
    return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
      .map(value => String(value).padStart(2, '0')).join(':');
  }

  function init(doc, win) {
    const clock = doc.getElementById('observatory-lst');
    if (!clock) return null;
    const localClock = doc.getElementById('browser-local-time');
    const utcClock = doc.getElementById('browser-utc-time');
    let site = null;
    let revision = 0, loading = false, stopped = false, pending = null;
    let configError = '';
    function render() {
      const now = win.Date ? win.Date.now() : Date.now();
      const date = new Date(now);
      const format = parts => parts.map(value => String(value).padStart(2, '0')).join(':');
      if (localClock) {
        localClock.textContent = 'Local ' + format([date.getHours(), date.getMinutes(), date.getSeconds()]);
        localClock.title = 'Browser local time · ' + Intl.DateTimeFormat().resolvedOptions().timeZone;
      }
      if (utcClock) {
        utcClock.textContent = 'UTC ' + format([date.getUTCHours(), date.getUTCMinutes(), date.getUTCSeconds()]);
        utcClock.title = 'Coordinated Universal Time · browser clock';
      }
      const hours = site ? getLocalMeanSiderealHours(now, site.longitude) : null;
      clock.textContent = 'LST ' + formatHours(hours);
      clock.title = site
        ? `${site.name} · longitude ${site.longitude}° (east positive), from config/telescope.json. Local mean sidereal time, calculated from the browser's UTC clock; approximate (UTC used for UT1).${configError ? ' ' + configError + ' Using the last loaded location.' : ''}`
        : 'Local sidereal time unavailable: ' + (configError || 'configure an observatory longitude in Telescope configuration (config/telescope.json).');
    }
    function setConfig(config) {
      revision++;
      configError = '';
      site = config && typeof config.longitude === 'number' && Number.isFinite(config.longitude) && Math.abs(config.longitude) <= 180
        ? {name: config.name || 'Observatory', longitude: config.longitude} : null;
      render();
    }
    async function refreshConfig() {
      if (loading || stopped) return;
      loading = true;
      const requestedRevision = revision;
      const controller = new AbortController();
      pending = controller;
      const timeout = win.setTimeout(() => controller.abort(), 10000);
      try {
        const response = await win.fetch('/api/web/telescope/config', {cache: 'no-store', signal: controller.signal});
        const envelope = await response.json();
        if (!response.ok || envelope.status !== 'success' || !envelope.payload?.config) throw new Error('Telescope configuration unavailable');
        // A configuration saved during this read takes precedence over its response.
        if (!stopped && revision === requestedRevision) setConfig(envelope.payload.config);
      } catch (_) {
        if (!stopped && revision === requestedRevision) {
          configError = 'Could not read Telescope configuration from WEB.';
          render();
        }
      } finally {
        win.clearTimeout(timeout);
        loading = false;
        pending = null;
      }
    }
    function resume() {
      render();
      if (!doc.hidden) refreshConfig();
    }
    render();
    const timer = win.setInterval(render, 1000);
    const configTimer = win.setInterval(refreshConfig, 60000);
    const ready = refreshConfig();
    doc.addEventListener('visibilitychange', resume);
    win.addEventListener('pageshow', resume);
    // Keep the timer for bfcache restores; navigation to a new document disposes it.
    return {setConfig, render, refreshConfig, ready, stop: () => {
      stopped = true; pending?.abort();
      win.clearInterval(timer); win.clearInterval(configTimer);
      doc.removeEventListener?.('visibilitychange', resume);
      win.removeEventListener?.('pageshow', resume);
    }};
  }
  if (typeof module !== 'undefined' && module.exports) module.exports = {getLocalMeanSiderealHours, formatHours, init};
  if (typeof document !== 'undefined') window.DmdSiderealClock = init(document, window);
})();
