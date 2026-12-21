/* Observation designer. All submissions use the authenticated local UI bridge. */
(function () {
  'use strict';
  const MODES = { SIDEREAL_TRACK: 'Sidereal tracking', NON_SIDEREAL_TRACK: 'Non-sidereal tracking', OFFSET_SCAN: 'Offset scan', FIVE_POINT_SCAN: 'Five-point scan', DRIFT_SCAN: 'Drift scan' };
  const SOURCES = { messier: 'Messier catalogue', icrs: 'Manual ICRS', galactic: 'Manual Galactic', solar: 'Solar-system body', altaz: 'Fixed AltAz', fixed: 'Dish fixed pointing' };
  const escape = value => String(value ?? '').replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
  const unwrap = value => value && typeof value === 'object' ? value.value : value;
  const STORAGE = 'dmd.observation-design.v1';
  const MAX_TARGETS = 500;
  const ICONS = { Edit: '<path d="m16 3 5 5L9 20l-6 1 1-6Z M13 6l5 5"/>',
    Copy: '<rect x="8" y="8" width="13" height="13" rx="2"/><path d="M16 8V3H3v13h5"/>',
    Up: '<path d="M12 20V4m-7 7 7-7 7 7"/>', Down: '<path d="M12 4v16m-7-7 7 7 7-7"/>',
    Remove: '<path d="M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7M14 10v7"/>' };
  const defaults = () => ({ name: '', direction: 'ALL', pointing: 'SIDEREAL_TRACK', source: 'messier', catalogue_id: 'M1', body: 'Sun', lon: 0, lat: 0,
    offset: -6, rate: 0.2, angle: 90, lead_seconds: 5, config: { feed_type: 'H3T_1420', gain: 'AUTO1', center_freq: 1420400000,
      bandwidth: 1000000, sample_rate: 2048000, integration_time: 60, spectral_resolution: 4096 } });
  function validateTarget(target, { checkSampleRateRange = true, checkFilterbankCapture = true } = {}) {
    if (!MODES[target.pointing]) throw new Error('Choose a pointing mode.');
    if (!SOURCES[target.source] || (target.source === 'fixed' && target.pointing !== 'DRIFT_SCAN')) throw new Error('Choose a compatible target source.');
    if (target.pointing === 'NON_SIDEREAL_TRACK' && target.source !== 'solar') throw new Error('Choose a solar-system body for non-sidereal tracking.');
    if (target.pointing === 'SIDEREAL_TRACK' && !['messier', 'icrs', 'galactic'].includes(target.source)) throw new Error('Choose sky coordinates for sidereal tracking.');
    const rate = target.config.sample_rate;
    if (!Number.isFinite(rate) || rate <= 0 || (checkSampleRateRange && rate > 100e6)) {
      throw new Error(`Sample rate${Number.isFinite(rate) ? ' (' + rate/1e6 + ' MHz)' : ''} must be greater than 0 and at most 100 MHz. Enter 6 for 6 MHz.`);
    }
    for (const field of ['center_freq', 'bandwidth', 'integration_time', 'spectral_resolution']) {
      if (!Number.isFinite(target.config[field]) || target.config[field] <= 0) throw new Error('Enter positive receiver settings and integration time.');
    }
    const size = target.config.spectral_resolution;
    if (!Number.isInteger(size) || size < 16 || size > 1048576) throw new Error('Spectral resolution must be a whole number from 16 to 1048576.');
    if (typeof target.config.gain === 'string' ? !/^AUTO\d*$/i.test(target.config.gain) : !Number.isFinite(target.config.gain) || target.config.gain < 0 || target.config.gain > 100) throw new Error('Gain must be 0–100 dB, AUTO, or AUTO followed by a group number.');
    if (['icrs', 'galactic', 'altaz'].includes(target.source) && (!Number.isFinite(target.lon) || target.lon < 0 || target.lon > 360 || !Number.isFinite(target.lat) || target.lat < (target.source === 'altaz' ? 0 : -90) || target.lat > 90)) throw new Error('Check the coordinate ranges.');
    if (['OFFSET_SCAN', 'FIVE_POINT_SCAN'].includes(target.pointing) && !Number.isFinite(target.offset)) throw new Error('Enter an offset in degrees.');
    if (target.pointing === 'FIVE_POINT_SCAN' && (target.offset < 0 || (target.offset === 0 && target.direction !== 'C'))) throw new Error('Five-point spacing must be positive (the centre point may use zero).');
    if (target.pointing === 'OFFSET_SCAN' && (!Number.isFinite(target.lead_seconds) || target.lead_seconds <= 0)) throw new Error('Enter a lead time greater than zero seconds.');
    if (target.pointing === 'OFFSET_SCAN' && (!Number.isFinite(target.rate) || !Number.isFinite(target.angle))) throw new Error('Enter the offset rate and position angle.');
    const fb = target.config.filter_bank;
    if (fb != null) {
      if (typeof fb !== 'object' || typeof fb.enabled !== 'boolean') throw new Error('Choose a filterbank output state.');
      for (const [key,title,min,max] of [['temporal_resolution','time resolution (ms)',1,1000],['gap_mean_duration','gap-fill averaging (ms)',0,1000],['sub_bandwidth','sub-bandwidth (MHz)',0,Infinity],['sub_center_freq','sub-band centre (MHz)',0,Infinity]]) {
        if (fb[key] != null && (!Number.isFinite(fb[key]) || fb[key] < min || fb[key] > max)) throw new Error(`Filterbank ${title}: enter a value between ${min} and ${max === Infinity ? 'the captured band limits' : max}.`);
      }
      if (!['uint8','uint16','float32','float64'].includes(fb.dtype ?? 'uint8')) throw new Error('Choose a valid filterbank export data type.');
      if (fb.enabled && checkFilterbankCapture) {
        const rate = target.config.sample_rate, width = fb.sub_bandwidth || rate, center = fb.sub_center_freq ?? target.config.center_freq;
        if (width > rate || Math.abs(center-target.config.center_freq)+width/2 > rate/2) throw new Error('Filterbank sub-band must fit within the captured sample-rate band.');
        const samples = Math.max(1,Math.round(rate*(fb.temporal_resolution || 1)/1000));
        const bins = Math.max(size,Math.round(samples*width/rate));
        if (bins > samples || bins % size !== 0) throw new Error('Filterbank time resolution, sub-bandwidth and spectral channels do not produce a compatible FFT. Increase time resolution or adjust bandwidth/channels.');
        const first = Math.floor(samples/2) + Math.round((center-target.config.center_freq)/(rate/samples)) - Math.floor(bins/2);
        if (first < 0 || first+bins > samples) throw new Error('Filterbank FFT bins fall outside the captured band; adjust sub-band centre, width or time resolution.');
      }
    }
    return target;
  }
  function altitudeSvg(data, timezone = 'UTC') {
    const left = 60, top = 24, width = 716, height = 250;
    const x = i => left + i / (data.times.length - 1) * width;
    const y = alt => top + (90-alt) / 180 * height;
    const path = values => values.map((value,i) => `${i ? 'L' : 'M'}${x(i).toFixed(2)},${y(value).toFixed(2)}`).join(' ');
    const time = new Intl.DateTimeFormat('en-GB', {timeZone:timezone,hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
    const date = new Intl.DateTimeFormat('en-GB', {timeZone:timezone,day:'2-digit',month:'short'});
    const grid = [-90,-60,-30,0,30,60,90].map(a => `<line class="${a === 0 ? 'design-chart-horizon' : 'design-chart-grid'}" x1="${left}" x2="${left+width}" y1="${y(a)}" y2="${y(a)}"/><text x="${left-10}" y="${y(a)+4}" text-anchor="end">${a}°</text>`).join('');
    const ticks = [...new Set(Array.from({length:7},(_,i) => Math.round(i*(data.times.length-1)/6)))].map(i => `<line class="design-chart-grid" x1="${x(i)}" x2="${x(i)}" y1="${top}" y2="${top+height}"/><text x="${x(i)}" y="300" text-anchor="middle">${time.format(new Date(data.times[i]))}<tspan x="${x(i)}" dy="17">${date.format(new Date(data.times[i]))}</tspan></text>`).join('');
    return `<svg viewBox="0 0 800 360" role="img" aria-label="${escape(data.name)} and Sun altitude over the next 24 hours"><title>${escape(data.name)} altitude at ${escape(data.dsh_id)}. Blue: target. Orange dashed: Sun. Shading: below horizon.</title><rect class="design-chart-below" x="${left}" y="${y(0)}" width="${width}" height="${height/2}"/>${grid}${ticks}<path class="design-chart-target" d="${path(data.altitude)}"/><path class="design-chart-sun" d="${path(data.sun_altitude)}"/><line id="design-altitude-cursor" class="design-chart-cursor" x1="${left}" x2="${left}" y1="${top}" y2="${top+height}"/><circle id="design-altitude-dot" class="design-chart-dot" cx="${left}" cy="${y(data.altitude[0])}" r="4"/><text transform="translate(16 150) rotate(-90)" text-anchor="middle">Altitude</text><text x="418" y="347" text-anchor="middle">Local time (${escape(timezone)})</text></svg>`;
  }
  async function requestApi(path, body) {
    const response = await fetch('/api/design/' + path, { method: body === undefined ? 'GET' : 'POST',
      headers: { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body), cache: 'no-store' });
    let data;
    try { data = await response.json(); }
    catch (_) { throw new Error(`Designer returned an unreadable response (HTTP ${response.status}). If the console was just updated, restart WEB and refresh.`); }
    if (!response.ok || data.status !== 'success') throw Object.assign(new Error(data.message || data.error || 'Designer request failed'), { code: data.code, obs_id: data.obs_id, status: response.status });
    return data;
  }
  function init(doc, win, api = requestApi) {
    const $ = id => doc.getElementById('design-' + id);
    if (!$('workspace')) return;
    const state = { targets: [], editing: null, options: null, busy: false, blocked: false, preview: null, submitted: false,
      selected: null, altitudeRequest: 0, altitudeData: null };
    const form = $('target-form');
    const field = key => form.elements.namedItem(key);
    const message = (text, error = false) => { $('message').textContent = text; $('message').classList.toggle('is-error', error); };
    const option = (value, title) => `<option value="${escape(value)}">${escape(title)}</option>`;
    const select = (key, title, choices) => `<label class="zk-field" data-field="${key}">${escape(title)}<select class="zk-select" name="${key}">${Object.entries(choices).map(([k, v]) => option(k, v)).join('')}</select></label>`;
    const input = (key, title, extra = '') => `<label class="zk-field" data-field="${key}">${escape(title)}<input class="zk-input" name="${key}" type="number" step="any" ${extra}></label>`;
    function positions(target) { return target.pointing === 'FIVE_POINT_SCAN' && (!target.direction || target.direction === 'ALL') ? 5 : 1; }
    function renderEditor() {
      const opts = state.options;
      $('target-inputs').innerHTML = select('pointing', 'Pointing mode', MODES) + select('source', 'Target source', SOURCES)
        + '<label class="zk-field">Target name (optional)<input class="zk-input" name="name" maxlength="255"></label>'
        + `<label class="zk-field" data-field="search">Find a Messier object<input class="zk-input" name="search" placeholder="Number, name or NGC identifier"></label>`
        + select('catalogue_id', 'Messier object', Object.fromEntries(opts.catalogue.targets.map(t => [t.id, `${t.id} · ${t.name}`])))
        + select('body', 'Solar-system body', Object.fromEntries(opts.bodies.map(b => [b, b])))
        + input('lon', 'RA / Galactic longitude / azimuth (°)', 'min="0" max="360"')
        + input('lat', 'Dec / Galactic latitude / altitude (°)', 'min="-90" max="90"')
        + input('offset', 'Initial offset / five-point spacing (°)', 'min="-180" max="180"')
        + select('direction','Five-point positions',{ALL:'Full pattern: C, N, S, E, W',C:'Centre only',N:'North only',S:'South only',E:'East only',W:'West only'})
        + input('rate', 'Offset rate (°/s)', 'min="-10" max="10"') + input('angle', 'Position angle (°)', 'min="0" max="360"')
        + input('lead_seconds', 'Lead time (s)', 'min="0" required');
      $('receiver-inputs').innerHTML = select('feed_type', 'Feed', Object.fromEntries(opts.feeds.map(f => [f, f])))
        + `<label class="zk-field">Gain (dB or AUTO group)<input class="zk-input" name="gain" required></label>`
        + input('center_freq', 'Centre frequency (MHz)', 'min="0.000001" required') + input('bandwidth', 'Bandwidth (MHz)', 'min="0.000001" required')
        + input('sample_rate', 'Sample rate (MHz)', 'min="0.000001" max="100" placeholder="e.g. 6 for 6 MHz" title="Enter MHz, e.g. 6 for 6 MHz; maximum 100 MHz" required') + input('integration_time', 'Integration per position (s)', 'min="0.001" max="86400" required')
        + select('spectral_resolution', 'Spectral resolution (channels)', Object.fromEntries([256,512,1024,2048,4096,8192,16384,32768,65536].map(n => [n,n])));
      $('filterbank-mode').innerHTML = select('fb_mode','Filterbank output',{none:'Not configured',enabled:'Enabled',disabled:'Disabled (retain settings)'});
      $('filterbank-inputs').innerHTML = input('fb_temporal','Time resolution (ms)', 'min="1" max="1000" placeholder="Default: 1 ms"')
        + input('fb_gap','Gap-fill averaging (ms)','min="0" max="1000" placeholder="Blank: 0 ms"')
        + select('fb_dtype','Export data type (SIGPROC)',{uint8:'uint8',uint16:'uint16',float32:'float32',float64:'float64'})
        + input('fb_bandwidth','Sub-bandwidth (MHz)','min="0" placeholder="Blank or 0: full captured band"')
        + input('fb_center','Sub-band centre (MHz)','min="0" placeholder="Blank: scan centre frequency"');
      writeEditor(defaults());
    }
    function readEditor() {
      const result = {};
      for (const key of ['pointing', 'source', 'catalogue_id', 'body','name','direction']) result[key] = field(key).value;
      for (const key of ['lon', 'lat', 'offset', 'rate', 'angle', 'lead_seconds']) result[key] = field(key).value === '' ? NaN : Number(field(key).value);
      result.config = {};
      for (const key of ['center_freq', 'bandwidth', 'sample_rate', 'integration_time', 'spectral_resolution']) result.config[key] = field(key).value === '' ? NaN : Number(field(key).value) * (['center_freq','bandwidth','sample_rate'].includes(key) ? 1e6 : 1);
      const gain = field('gain').value.trim().toUpperCase();
      result.config.gain = /^AUTO/.test(gain) ? gain : gain === '' ? NaN : Number(gain);
      result.config.feed_type = field('feed_type').value;
      if (field('fb_mode').value !== 'none') {
        const optional = (name,scale=1) => field(name).value === '' ? null : Number(field(name).value)*scale;
        result.config.filter_bank = {_type:'FilterBank',enabled:field('fb_mode').value === 'enabled',
          temporal_resolution:optional('fb_temporal'),gap_mean_duration:optional('fb_gap'),dtype:field('fb_dtype').value,
          sub_bandwidth:optional('fb_bandwidth',1e6),sub_center_freq:optional('fb_center',1e6)};
      }
      return result;
    }
    function writeEditor(target) {
      field('lead_seconds').value = defaults().lead_seconds;
      const fb = target.config.filter_bank;
      state.editorHadFilterbank = !!fb;
      field('fb_mode').value = fb ? (fb.enabled ? 'enabled' : 'disabled') : 'none';
      field('fb_temporal').value = fb ? fb.temporal_resolution ?? '' : 1;
      field('fb_gap').value = fb ? fb.gap_mean_duration === undefined ? 1 : fb.gap_mean_duration ?? '' : 1;
      field('fb_dtype').value = fb?.dtype || 'uint8';
      field('fb_bandwidth').value = fb?.sub_bandwidth == null ? '' : fb.sub_bandwidth/1e6;
      field('fb_center').value = fb?.sub_center_freq == null ? '' : fb.sub_center_freq/1e6;
      field('name').value = target.name || '';
      field('direction').value = target.direction || 'ALL';
      const resolution = field('spectral_resolution');
      if (![...resolution.options].some(o => o.value === String(target.config.spectral_resolution))) {
        const extra = doc.createElement('option');extra.value = target.config.spectral_resolution;extra.textContent = target.config.spectral_resolution;resolution.append(extra);
      }
      for (const [key, value] of Object.entries(target)) if (key !== 'config' && field(key)) field(key).value = value;
      for (const [key, value] of Object.entries(target.config)) if (field(key)) field(key).value = value / (['center_freq','bandwidth','sample_rate'].includes(key) ? 1e6 : 1) || value;
      field('gain').value = target.config.gain;
      visibility();
    }
    function visibility() {
      const mode = field('pointing').value;
      const allowed = mode === 'NON_SIDEREAL_TRACK' ? ['solar'] : mode === 'DRIFT_SCAN' ? ['fixed','altaz','messier','icrs','galactic','solar'] : mode === 'SIDEREAL_TRACK' ? ['messier','icrs','galactic'] : ['messier','icrs','galactic','solar'];
      [...field('source').options].forEach(o => { o.disabled = !allowed.includes(o.value); });
      if (!allowed.includes(field('source').value)) field('source').value = allowed[0];
      const source = field('source').value;
      field('lon').closest('label').firstChild.textContent = source === 'icrs' ? 'Right ascension (°, 0–360)' : source === 'galactic' ? 'Galactic longitude (°, 0–360)' : 'Azimuth (°, 0–360)';
      field('lat').closest('label').firstChild.textContent = source === 'icrs' ? 'Declination (°, −90 to 90)' : source === 'galactic' ? 'Galactic latitude (°, −90 to 90)' : 'Altitude (°, 0–90)';
      field('lat').min = source === 'altaz' ? '0' : '-90';
      const shown = { name:['icrs','galactic','altaz','fixed'].includes(source), search: source === 'messier', catalogue_id: source === 'messier', body: source === 'solar', lon: ['icrs','galactic','altaz'].includes(source), lat: ['icrs','galactic','altaz'].includes(source), offset: ['OFFSET_SCAN','FIVE_POINT_SCAN'].includes(mode), direction:mode === 'FIVE_POINT_SCAN', rate: mode === 'OFFSET_SCAN', angle: mode === 'OFFSET_SCAN', lead_seconds: mode === 'OFFSET_SCAN' };
      for (const [key, show] of Object.entries(shown)) { field(key).closest('label').hidden = !show; field(key).disabled = !show; }
      const obj = state.options.catalogue.targets.find(t => t.id === field('catalogue_id').value);
      $('source-info').textContent = source === 'messier' && obj ? `ICRS: RA ${obj.ra.toFixed(5)}°, Dec ${obj.dec.toFixed(5)}°. ${obj.note || ''}` : source === 'altaz' ? 'Drift scans hold this fixed altitude and azimuth while the sky moves past.' : 'Manual coordinates are decimal degrees.';
      if (mode === 'DRIFT_SCAN' && source !== 'altaz') $('source-info').textContent += ' A fixed DRIFT dish uses its configured physical pointing. Sky coordinates identify the source and do not command tracking. A movable dish needs explicit Fixed AltAz.';
      if (source === 'fixed') $('source-info').textContent = 'Uses the selected DRIFT dish’s configured physical pointing; no target coordinates are required.';
      $('scan-info').textContent = mode === 'FIVE_POINT_SCAN' ? 'Adds five positions in order: centre, north, south, east, west. Integration time applies to each position.' : mode === 'OFFSET_SCAN' ? `Offset at end: ${(Number(field('offset').value) + Number(field('rate').value) * Number(field('integration_time').value)).toFixed(2)}°. Position angle: 0° north–south, 90° east–west. Add a second target with a reversed rate for the return sweep. Allow time for the digitiser to settle before the dish and digitiser start together.` : '';
      if (mode === 'FIVE_POINT_SCAN' && field('direction').value !== 'ALL') $('scan-info').textContent = `Adds only the ${field('direction').selectedOptions?.[0]?.textContent || field('direction').value} position, preserving the point order of imported definitions.`;
      const configured = field('fb_mode').value !== 'none';
      $('filterbank-inputs').hidden = !configured;
      for (const key of ['fb_temporal','fb_gap','fb_dtype','fb_bandwidth','fb_center']) field(key).disabled = !configured;
      $('filterbank-help').textContent = configured ? 'Times are milliseconds. Blank time resolution uses 1 ms; blank gap averaging uses 0 ms. Optional sub-band frequencies use MHz. Data type and gap filling apply during SIGPROC export; per-scan -fb.dat files contain float32 spectra.' : 'Enable filterbank output to add settings to this target. Not configured removes the filter_bank object from the target.';
    }
    function design() { return { title: $('title').value, description: $('description').value, dsh_id: $('dish').value, targets: state.targets, settings:state.settings || {} }; }
    function editorDirty() { return state.editing !== null && JSON.stringify(readEditor()) !== state.editorBaseline; }
    function changed() { state.preview = null; state.estimate = null; $('json').hidden = true; $('download').disabled = true; state.submitted = false; update(); }
    function update() {
      const count = state.targets.reduce((n,t) => n + positions(t), 0);
      const seconds = state.targets.reduce((n,t) => n + t.config.integration_time * positions(t), 0);
      $('count').textContent = state.targets.length ? `${state.targets.length} target entries · ${count} scan positions` : 'Add your first target using the form.';
      $('summary').innerHTML = `<dt>Scan positions</dt><dd>${count}</dd><dt>Integration requested</dt><dd>${escape(seconds)} s</dd>`;
      if (state.estimate) {
        const {integration, slew, overhead, total} = state.estimate;
        $('summary').innerHTML += `<dt>Planned integration</dt><dd>${escape(integration)} s</dd><dt>Slewing outside LOAD</dt><dd>${escape(slew)} s</dd><dt>Other overheads</dt><dd>${escape(overhead)} s</dd><dt>Estimated total</dt><dd>${escape(total)} s</dd>`;
      }
      const disabled = state.busy || state.blocked || state.submitted || !state.options || !state.targets.length || !$('dish').value || !$('title').value.trim() || editorDirty() || win.DmdSession?.can_edit === false;
      $('submit').disabled = disabled || state.options?.tm_connected === false; $('preview').disabled = state.busy;
      $('availability').textContent = !state.options ? 'Loading saved dish configuration…'
        : state.options.tm_connected === false
          ? 'TM is unavailable. You can design, preview and download JSON. Start TM and refresh dishes to enable submission.'
          : 'Design uses the saved dish configuration. Submission validates against the live TM configuration.';
      $('target-fields').disabled = state.busy || !state.options;
      $('refresh').disabled = state.busy;
      $('new').disabled = state.busy || !state.options;
      for (const id of ['open','file','new-observation']) $(id).disabled = state.busy || !state.options;
      $('undo-replace').disabled = state.busy;
      $('import-apply').disabled = state.busy || !state.imported;
      $('title').disabled = $('description').disabled = $('dish').disabled = state.busy;
      $('targets').querySelectorAll('button').forEach(b => { b.disabled = state.busy || b.dataset.boundary === 'true'; });
    }
    function label(t) { return t.source === 'messier' ? t.catalogue_id : t.source === 'solar' ? t.body : t.name || (t.source === 'fixed' ? 'Dish fixed pointing' : `${t.source.toUpperCase()} ${t.lon}°, ${t.lat}°`); }
    function clearAltitude() {
      state.altitudeRequest++; state.selected = null; state.altitudeData = null;
      $('altitude-plot').hidden = true; $('altitude-note').textContent = ''; $('altitude-readout').textContent = '';
      $('altitude-message').textContent = ''; $('altitude-stats').textContent = '';
      $('altitude-title').textContent = 'Click a target in the sequence, or use Altitude preview above.';
    }
    function altitudeReadout(index) {
      const data = state.altitudeData; if (!data) return;
      state.altitudeIndex = Math.max(0, Math.min(data.times.length-1,index));
      const i = state.altitudeIndex;
      const time = new Intl.DateTimeFormat('en-GB', {timeZone:state.timezone,day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(new Date(data.times[i]));
      $('altitude-readout').textContent = `${time} · target ${data.altitude[i].toFixed(1)}° · Sun ${data.sun_altitude[i].toFixed(1)}°`;
      const x = 60 + i/(data.times.length-1)*716, y = 24 + (90-data.altitude[i])/180*250;
      $('altitude-cursor').setAttribute('x1',x); $('altitude-cursor').setAttribute('x2',x);
      $('altitude-dot').setAttribute('cx',x); $('altitude-dot').setAttribute('cy',y);
    }
    async function showAltitude(target, scroll = true) {
      if (!target) return;
      const request = ++state.altitudeRequest;
      state.selected = target; state.altitudeData = null; renderTargets();
      $('altitude-title').textContent = `${label(target)} · ${$('dish').value || 'select a dish'}`;
      $('altitude-message').textContent = 'Calculating altitude for the next 24 hours…';
      $('altitude-plot').hidden = true; $('altitude-note').textContent = ''; $('altitude-readout').textContent = ''; $('altitude-stats').textContent = '';
      if (scroll) $('altitude-panel').scrollIntoView({behavior:'smooth',block:'nearest'});
      try {
        if (!$('dish').value) throw new Error('Select a dish to calculate target altitude.');
        const query = new URLSearchParams({dsh_id:$('dish').value,source:target.source});
        for (const key of ['catalogue_id','body','lon','lat']) if (target[key] !== undefined) query.set(key,target[key]);
        const response = await api('altitude?' + query);
        if (request !== state.altitudeRequest) return;
        const data = response.payload;
        if (!Array.isArray(data.times) || data.times.length < 2 || ![data.altitude,data.sun_altitude].every(series => Array.isArray(series) && series.length === data.times.length && series.every(Number.isFinite))) throw new Error('Altitude service returned an invalid curve.');
        state.altitudeData = data;
        state.timezone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
        $('altitude-title').textContent = `${data.name} · ${data.dsh_id} · ${data.latitude}°, ${data.longitude}°`;
        $('altitude-plot').innerHTML = altitudeSvg(data,state.timezone); $('altitude-plot').hidden = false;
        $('altitude-message').textContent = '';
        const maximum = Math.max(...data.altitude);
        $('altitude-stats').textContent = `Now: ${data.altitude[0].toFixed(1)}° · Highest in next 24 h: ${maximum.toFixed(1)}°`;
        $('altitude-note').textContent = data.note + ' Move over the chart or use ← / → to inspect times.';
        altitudeReadout(0);
      } catch (error) { if (request === state.altitudeRequest) $('altitude-message').textContent = error.message; }
    }
    $('altitude-editor').addEventListener('click', () => showAltitude(readEditor()));
    $('altitude-plot').addEventListener('pointermove', event => {
      if (!state.altitudeData) return;
      const bounds = $('altitude-plot').querySelector('svg').getBoundingClientRect();
      const position = ((event.clientX-bounds.left)/bounds.width*800-60)/716;
      altitudeReadout(Math.round(position*(state.altitudeData.times.length-1)));
    });
    $('altitude-plot').addEventListener('keydown', event => {
      if (!state.altitudeData || !['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
      event.preventDefault();
      altitudeReadout(event.key === 'Home' ? 0 : event.key === 'End' ? state.altitudeData.times.length-1 : state.altitudeIndex + (event.key === 'ArrowLeft' ? -1 : 1));
    });
    function renderTargets() {
      $('targets').innerHTML = state.targets.map((t,i) => `<li data-target-index="${i}" class="${state.selected === t ? 'is-selected' : ''}"><div><button type="button" class="design-target-select" data-view-target="${i}" aria-pressed="${state.selected === t}" title="Edit target and show altitude over the next 24 hours">${i+1}. ${escape(label(t))}</button><p>${escape(MODES[t.pointing])} · ${escape(t.config.integration_time)} s${positions(t) > 1 ? ' × 5' : t.pointing === 'FIVE_POINT_SCAN' ? ' · ' + escape(t.direction) : ''}</p><span class="design-help">${escape(t.config.feed_type)} · ${(t.config.center_freq / 1e6).toFixed(4)} MHz · sample ${escape(t.config.sample_rate / 1e6)} MHz · gain ${escape(t.config.gain)}</span></div><div class="zk-actions design-target-actions">${Object.keys(ICONS).map(action => `<button type="button" class="zk-icon-btn" data-action="${action}" data-index="${i}" data-boundary="${(action === 'Up' && i === 0) || (action === 'Down' && i === state.targets.length-1)}" aria-label="${action} target ${i+1}" title="${action} target"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true">${ICONS[action]}</svg></button>`).join('')}</div></li>`).join('');
      update();
    }
    function editHeading() { $('editor-heading').textContent = `Edit target ${state.editing+1} · ${label(state.targets[state.editing])}`; }
    function beginEdit(index) {
      if (!state.targets[index]) return;
      if (state.editing === index) return; // Keep any changes already in the form.
      if (editorDirty()) { message('Update target or Cancel edit before selecting another target.', true); return; }
      state.editing = index; writeEditor(state.targets[index]); state.editorBaseline = JSON.stringify(readEditor());
      editHeading(); $('add').textContent = 'Update target'; $('cancel').hidden = false;
      showAltitude(state.targets[index], false);
      $('editor-panel').scrollIntoView({behavior:'smooth',block:'nearest'});
      message(`Editing target ${index+1}. Click Update target to apply changes.`); update();
    }
    function cancelEdit() { state.editing = null; state.editorBaseline = null; $('editor-heading').textContent = 'Add a target'; $('add').textContent = 'Add target'; $('cancel').hidden = true; update(); }
    $('new').addEventListener('click', () => {
      if (editorDirty()) { message('Update target or Cancel edit before adding a new target.', true); return; }
      cancelEdit(); writeEditor(defaults()); clearAltitude(); renderTargets();
      $('editor-panel').scrollIntoView({behavior:'smooth',block:'nearest'});
    });
    form.addEventListener('submit', event => {
      event.preventDefault();
      try {
        const target = validateTarget(readEditor());
        if (state.targets.reduce((sum,t,i) => sum + (i === state.editing ? 0 : positions(t)),0) + positions(target) > MAX_TARGETS) throw new Error(`Maximum ${MAX_TARGETS} scan positions.`);
        if (state.editing === null) { if (state.targets.length >= MAX_TARGETS) throw new Error(`Maximum ${MAX_TARGETS} target entries.`); state.targets.push(target); }
        else { if (state.selected === state.targets[state.editing]) state.selected = target; state.targets[state.editing] = target; }
        cancelEdit(); changed(); renderTargets(); message('Target sequence updated.');
        if (state.selected === target) showAltitude(target, false);
      } catch (error) { message(error.message, true); }
    });
    $('cancel').addEventListener('click', cancelEdit);
    form.addEventListener('input', event => {
      if (event.target.name === 'search') {
        const query = event.target.value.toLowerCase().replace(/\s/g, '');
        [...field('catalogue_id').options].forEach(o => { o.hidden = !o.textContent.toLowerCase().replace(/\s/g, '').includes(query); });
      }
      visibility(); update();
    });
    form.addEventListener('change', event => {
      if (event.target.name === 'fb_mode' && field('fb_mode').value === 'enabled' && !state.editorHadFilterbank) {
        const rate = Number(field('sample_rate').value)*1e6, channels = Number(field('spectral_resolution').value);
        if (rate > 0 && channels > 0) {
          const ms = Math.ceil(Math.max(channels,rate/1000)/channels)*channels*1000/rate;
          if (ms <= 1000) field('fb_temporal').value = ms;
        }
      }
      if (event.target.name === 'fb_mode') state.editorHadFilterbank = field('fb_mode').value !== 'none';
      if (event.target.name === 'pointing' && field('pointing').value === 'FIVE_POINT_SCAN' && Number(field('offset').value) <= 0) field('offset').value = 2;
      visibility(); update();
    });
    $('targets').addEventListener('click', event => {
      if (state.busy) return;
      const button = event.target.closest('[data-action]');
      if (!button) {
        const row = event.target.closest('[data-view-target], [data-target-index]');
        if (row) beginEdit(Number(row.dataset.viewTarget ?? row.dataset.targetIndex));
        return;
      }
      const i = Number(button.dataset.index), action = button.dataset.action;
      if (action === 'Edit') {
        beginEdit(i); return;
      }
      if (editorDirty()) { message('Update target or Cancel edit before changing the sequence.', true); return; }
      const editingTarget = state.editing === null ? null : state.targets[state.editing];
      if (action === 'Remove') { const removed = state.targets.splice(i,1)[0]; if (state.selected === removed) clearAltitude(); }
      if (action === 'Copy') {
        if (state.targets.reduce((sum,t) => sum + positions(t),0) + positions(state.targets[i]) > MAX_TARGETS) { message(`Maximum ${MAX_TARGETS} scan positions.`,true);return; }
        state.targets.splice(i+1,0,JSON.parse(JSON.stringify(state.targets[i])));
      }
      const j = action === 'Up' ? i-1 : action === 'Down' ? i+1 : -1;
      if (j >= 0 && j < state.targets.length) [state.targets[i],state.targets[j]] = [state.targets[j],state.targets[i]];
      if (editingTarget) {
        const index = state.targets.indexOf(editingTarget);
        if (index < 0) cancelEdit(); else { state.editing = index; editHeading(); }
      }
      changed(); renderTargets();
    });
    for (const id of ['title','description','dish']) $(id).addEventListener('input', () => { changed(); if (id === 'dish') { message(''); dishInfo(); if (state.selected) showAltitude(state.selected, false); } });
    function dishInfo() {
      const dish = state.options?.dishes.find(d => d.dsh_id === $('dish').value);
      $('dish-info').textContent = dish ? `${dish.short_desc || dish.dsh_id} · ${dish.diameter} m · digitiser ${dish.dig_id || 'unassigned'} · lat ${dish.latitude}°, lon ${dish.longitude}° · driver ${unwrap(dish.driver_type)}` : 'Select a dish from the active telescope model.';
    }
    $('save').addEventListener('click', () => {
      try { win.localStorage.setItem(STORAGE, JSON.stringify({version:1,...design(), editor: state.options ? readEditor() : null})); message('Draft saved in this browser. It will be restored when you reopen the console.'); }
      catch (_) { message('This browser could not save the draft.', true); }
    });
    function applyDesign(data, remember = true, strict = true) {
      const targets = data.targets.map(target => ({...defaults(),...target,config:{...defaults().config,...target.config}}));
      targets.forEach(target => validateTarget(target,{checkSampleRateRange:strict,checkFilterbankCapture:false}));
      if (remember) state.previousDesign = JSON.parse(JSON.stringify(design()));
      state.targets = targets;state.settings = data.settings || {};
      clearAltitude();cancelEdit();
      $('title').value = data.title || '';$('description').value = data.description || '';
      const dish = state.options.dishes.find(d => d.dsh_id === data.dsh_id);
      $('dish').value = dish ? data.dsh_id : '';
      writeEditor(defaults());changed();renderTargets();dishInfo();
      $('undo-replace').hidden = !state.previousDesign;
      return !!dish;
    }
    $('open').addEventListener('click', () => {
      if (editorDirty()) { message('Update target or Cancel edit before opening another observation.',true);return; }
      $('file').click();
    });
    $('file').addEventListener('change', async () => {
      const file = $('file').files?.[0]; if (!file || state.busy) return;
      $('file').value = '';
      state.busy = true;state.imported = null;update();
      $('import-title').textContent = `Open observation · ${file.name}`;
      $('import-message').textContent = 'Reading and validating observation definition…';
      $('import-choices').innerHTML = '';$('import-apply').disabled = true;
      if (!$('import-dialog').open) $('import-dialog').showModal();
      try {
        if (file.size > 1024*1024) throw new Error('Choose an observation definition smaller than 1 MiB.');
        let definition;
        try { definition = JSON.parse(await file.text()); } catch (_) { throw new Error('This file is not valid JSON. Your current design has been kept.'); }
        const response = await api('import',{definition});
        state.imported = response.payload.observations;
        $('import-choices').innerHTML = state.imported.map((obs,i) => option(i,`${obs.title || 'Untitled observation'} · ${obs.dsh_id || 'no dish'} · ${obs.targets.length} targets`)).join('');
        $('import-choices').value = '0';$('import-apply').disabled = false;
        $('import-message').textContent = 'Choose an observation to load into the editor. Injection will use a new ID and NOW scheduling; recorded execution state is cleared. Filterbank, timeout and calibration settings are retained.';
      } catch (error) { $('import-message').textContent = error.message; }
      finally { state.busy = false;update(); }
    });
    $('import-apply').addEventListener('click', () => {
      try {
        const selected = state.imported?.[Number($('import-choices').value)];
        if (!selected) return;
        const dishAvailable = applyDesign(selected);
        $('import-dialog').close();
        message(dishAvailable ? 'Observation loaded. Select any target to edit it, then preview or download JSON.' : `Observation loaded. Dish ${selected.dsh_id || '(unspecified)'} is not in the selected configuration profile; select a configured dish.`,!dishAvailable);
      } catch (error) { $('import-message').textContent = error.message; }
    });
    $('import-close').addEventListener('click', () => $('import-dialog').close());
    $('new-observation').addEventListener('click', () => {
      if (editorDirty()) { message('Update target or Cancel edit before creating a new observation.',true);return; }
      applyDesign({title:'',description:'',dsh_id:'',targets:[],settings:{}});
      message('New observation ready. Enter a title, select a dish and add targets.');
    });
    $('undo-replace').addEventListener('click', () => {
      if (editorDirty()) { message('Update target or Cancel edit before restoring the previous design.',true);return; }
      if (!state.previousDesign) return;
      applyDesign(state.previousDesign,false,false);state.previousDesign = null;$('undo-replace').hidden = true;
      message('Previous observation design restored.');
    });
    async function load(refresh = false) {
      state.busy = true; update();
      try {
        const selected = $('dish').value;
        state.options = (await api(refresh ? 'options?refresh=1' : 'options')).payload;
        $('dish').innerHTML = option('', 'Select dish') + state.options.dishes.map(d => option(d.dsh_id, `${d.dsh_id} · ${d.short_desc || ''} · ${d.dig_id || 'no digitiser'}`)).join('');
        if (!field('pointing')) renderEditor();
        $('dish').value = selected;
        if (!state.restored) {
          state.restored = true;
          try {
            const draft = JSON.parse(win.localStorage.getItem(STORAGE));
            if (draft?.version === 1 && Array.isArray(draft.targets)) {
              for (const target of draft.targets) {
                if (target.lead_seconds === undefined) target.lead_seconds = defaults().lead_seconds;
              }
              draft.targets.forEach(t => validateTarget(t, {checkSampleRateRange:false,checkFilterbankCapture:false})); state.targets = draft.targets; state.settings = draft.settings || {}; $('title').value = draft.title || ''; $('description').value = draft.description || ''; $('dish').value = draft.dsh_id || '';
              if (draft.editor) writeEditor(draft.editor); message('Saved draft restored.');
            }
          } catch (_) { message('Saved draft could not be restored.'); }
        }
        if (refresh) {
          state.estimate = null;
          if (selected && !state.options.dishes.some(d => d.dsh_id === selected)) message(`Dish ${selected} is no longer present in the saved configuration. Choose an available dish.`, true);
          else message('Dish list refreshed from saved configuration.');
        }
        dishInfo(); renderTargets(); if (state.selected) showAltitude(state.selected, false);
      } catch (error) { message(error.message, true); }
      finally { state.busy = false; update(); }
    }
    $('refresh').addEventListener('click', () => load(true));
    async function send(operation) {
      if (state.busy || (operation === 'submit' && state.blocked)) return;
      if (operation === 'submit' && state.options?.tm_connected === false) {
        message('TM is unavailable. Start TM and refresh dishes before submitting. Design and JSON preview remain available.', true);
        return;
      }
      if (operation === 'preview') {
        state.estimate = null;
        $('json').hidden = true; $('download').disabled = true;
        $('json-message').textContent = 'Validating observation definition…';
        if (!$('json-dialog').open) $('json-dialog').showModal();
      }
      state.busy = true; update(); message(operation === 'submit' ? 'Submitting to Telescope Manager…' : 'Validating observation definition…');
      let sent = false;
      try {
        if (!state.options) throw new Error('Refresh dishes to connect to WEB before previewing an observation.');
        if (!$('title').value.trim()) throw new Error('Enter an observation title first.');
        if (!$('dish').value) throw new Error('Select a dish first.');
        if (!state.targets.length) throw new Error('Add at least one target to the sequence first.');
        if (editorDirty()) throw new Error('Update the target or cancel its edit before previewing the observation.');
        state.targets.forEach((target,i) => {
          try { validateTarget(target); }
          catch (error) { throw new Error(`Target ${i+1} (${label(target)}): ${error.message} Use the pencil icon to edit this saved target, then Update target.`); }
        });
        sent = true;
        const response = await api(operation, design());
        if (operation === 'preview') {
          state.preview = response.payload;
          state.estimate = response.estimate;
          $('json').textContent = JSON.stringify(state.preview,null,2);
          $('json').hidden = false;
          $('download').disabled = false;
          const timing = state.estimate;
          const detail = timing ? `Estimated duration ${state.preview.obs_list[0].estimated_observation_duration} (${timing.integration} s integration, ${timing.slew} s slewing, ${timing.overhead} s overhead). ${timing.warnings.join(' ')}` : '';
          $('json-message').textContent = `Definition validated. ${detail} UTC times and observation ID are regenerated when you submit.`;
          message('JSON preview ready.');
        }
        else { state.submitted = true; message(`Telescope Manager accepted ${response.obs_id}. ${response.message}`); }
      } catch (error) {
        if (operation === 'preview') $('json-message').textContent = error.message;
        if (operation === 'submit' && sent && ((!error.status && !error.code) || error.code === 'outcome_unknown')) state.blocked = true;
        message(`${error.message}${error.obs_id ? '\nObservation ID: ' + error.obs_id : ''}${state.blocked ? '\nCheck the schedule before reloading this designer to retry.' : ''}`, true);
      } finally { state.busy = false; update(); }
    }
    $('preview').addEventListener('click', () => send('preview'));
    $('json-close').addEventListener('click', () => $('json-dialog').close());
    $('submit').addEventListener('click', () => send('submit'));
    $('download').addEventListener('click', () => {
      if (!state.preview) return;
      const url = URL.createObjectURL(new Blob([JSON.stringify(state.preview,null,2)], {type:'application/json'}));
      const link = doc.createElement('a'); link.href = url; link.download = state.preview.obs_list[0].obs_id + '.json'; link.click(); setTimeout(() => URL.revokeObjectURL(url),1000);
    });
    update(); Promise.resolve(win.DmdAuthReady).then(() => load()).catch(error => message(error.message, true));
  }
  if (typeof module !== 'undefined') module.exports = { init, validateTarget, defaults, altitudeSvg };
  if (typeof document !== 'undefined') init(document, window);
})();
