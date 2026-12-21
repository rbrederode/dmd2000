const test = require('node:test');
const assert = require('node:assert/strict');
const { init, defaults, validateTarget, altitudeSvg } = require('../../ui/frontend_prototype/design.js');

test('receiver settings and compatible coordinates are required', () => {
  validateTarget(defaults());
  for (const change of [t => t.config.sample_rate = NaN, t => t.config.gain = '',
    t => t.config.spectral_resolution = 1000.5, t => t.source = 'altaz', t => t.source = 'fixed']) {
    const target = defaults(); change(target); assert.throws(() => validateTarget(target));
  }
  const reverse = defaults(); Object.assign(reverse, {pointing:'OFFSET_SCAN', source:'solar', offset:6, rate:-.2});
  validateTarget(reverse); assert.equal(reverse.offset + 60 * reverse.rate, -6);
});

function harness({failure, readOnly = false, draft, imported, tmConnected = true} = {}) {
  const fields = new Map(), elements = new Map(), calls = [], storage = new Map();
  if (draft) storage.set('dmd.observation-design.v1',JSON.stringify(draft));
  class Element {
    constructor() { this.listeners = {}; this._value = ''; this.options = []; this.label = {firstChild:{textContent:''},hidden:false}; this.classList = {toggle(){}}; }
    get value() { return this._value; }
    set value(value) { this._value = String(value); }
    set innerHTML(html) {
      this.html = html;
      for (const match of html.matchAll(/<(input|select)[^>]*name="([^"]+)"[^>]*>([\s\S]*?)(?:<\/select>|(?=<\/label>))/g)) {
        const item = new Element();
        if (match[1] === 'select') item.options = [...match[3].matchAll(/<option value="([^"]*)">([^<]*)<\/option>/g)].map(m => ({value:m[1],textContent:m[2]}));
        fields.set(match[2],item);
      }
    }
    get innerHTML() { return this.html; }
    addEventListener(name, fn) { this.listeners[name] = fn; }
    async emit(name, data = {}) { return this.listeners[name]?.({preventDefault(){},...data}); }
    closest() { return this.label; }
    querySelectorAll() { return []; }
    scrollIntoView() {}
    setAttribute(key,value) { this[key] = String(value); }
    showModal() { this.open = true; }
    close() { this.open = false; }
    append(child) { this.options.push(child); }
    click() { return this.emit('click'); }
  }
  const get = id => { if (!elements.has(id)) elements.set(id,new Element()); return elements.get(id); };
  get('design-target-form').elements = {namedItem:name => fields.get(name)};
  const doc = {getElementById:get,createElement:() => new Element()};
  const win = {DmdSession:{can_edit:!readOnly}, localStorage:{getItem:k => storage.get(k),setItem:(k,v) => storage.set(k,v)}};
  async function api(path, body) {
    calls.push({path,body:body && structuredClone(body)});
    if (path.split('?')[0] === 'options') return {payload:{tm_connected:tmConnected, dishes:[{dsh_id:'dish003',dig_id:'dig003',diameter:3,latitude:53,longitude:-2,driver_type:'MD01'}],
      feeds:['H3T_1420','LOAD'],bodies:['Sun','Moon'],catalogue:{targets:[{id:'M1',name:'Crab',ra:83.6,dec:22}]}}};
    if (path.startsWith('altitude?')) return {payload:{name:'Crab',dsh_id:'dish003',latitude:53,longitude:-2,
      times:['2026-11-30T14:00:00Z','2026-12-01T02:00:00Z','2026-12-01T14:00:00Z'],
      altitude:[20,60,20],sun_altitude:[10,-40,10],note:'Target centre shown.'}};
    if (failure) throw Object.assign(new Error('Not confirmed'),failure);
    if (path === 'import') return {payload:{observations:imported || [{title:'Imported',description:'From disk',dsh_id:'dish003',targets:[defaults()]}]}};
    return path === 'preview' ? {payload:{obs_list:[{obs_id:'preview-only', estimated_observation_duration:'00:02:40'}]},
      estimate:{integration:120,slew:20,overhead:20,total:160,warnings:[]}} : {obs_id:'ODT-test',message:'Accepted by TM'};
  }
  init(doc,win,api);
  const ready = () => new Promise(resolve => setImmediate(resolve));
  const $ = id => get('design-'+id);
  const choose = async (key,value) => {fields.get(key).value=value; await $('target-form').emit('change',{target:{name:key}});};
  const rowAction = async (action,index) => $('targets').emit('click',{target:{closest:() => ({dataset:{action,index:String(index)}})}});
  const selectTarget = async index => $('targets').emit('click',{target:{closest:selector => selector === '[data-action]' ? null : {dataset:{viewTarget:String(index)}}}});
  return { $,fields,calls,ready,choose,rowAction,selectTarget,storage };
}

test('target lifecycle, drafts, MHz conversion and actual submission result', async () => {
  const h = harness(); await h.ready();
  h.$('title').value = 'Solar drives'; h.$('dish').value = 'dish003';
  assert.equal(h.fields.get('lead_seconds').disabled,true);
  await h.choose('pointing','OFFSET_SCAN'); await h.choose('source','solar');
  assert.equal(h.fields.get('lead_seconds').disabled,false);
  assert.equal(h.fields.get('lead_seconds').value,'5');
  h.fields.get('center_freq').value = '1430';
  await h.$('target-form').emit('submit');
  await h.rowAction('Copy',0);
  await h.rowAction('Edit',1);
  assert.equal(h.$('submit').disabled,false); // Selecting an unchanged target is safe to preview/submit.
  h.fields.get('offset').value = '6'; h.fields.get('rate').value = '-0.2';
  h.fields.get('lead_seconds').value = '7.25';
  await h.$('target-form').emit('submit');
  await h.$('save').emit('click');
  const draft = JSON.parse([...h.storage.values()][0]);
  assert.equal(draft.targets.length,2); assert.equal(draft.targets[0].config.center_freq,1430000000);
  assert.equal(draft.targets[1].rate,-.2);
  assert.deepEqual(draft.targets.map(t => t.lead_seconds),[5,7.25]);
  await h.$('preview').emit('click');
  assert.equal(h.calls.at(-1).path,'preview'); assert.equal(h.$('json-dialog').open,true); assert.equal(h.$('json').hidden,false);
  assert.match(h.$('json-message').textContent,/Estimated duration 00:02:40/);
  assert.match(h.$('summary').innerHTML,/Estimated total.*160 s/);
  assert.equal(h.$('download').disabled,false);
  assert.equal(h.calls.filter(c => c.path === 'submit').length,0);
  await h.$('submit').emit('click');
  assert.match(h.$('message').textContent,/Telescope Manager accepted ODT-test/);
  assert.equal(h.$('submit').disabled,true);
  assert.equal(h.calls.at(-1).body.targets.length,2);
  assert.equal(h.calls.at(-1).body.targets[1].lead_seconds,7.25);
});

test('TM offline permits target editing, drafts, altitude and JSON export but blocks injection',async()=>{
  const h=harness({tmConnected:false});await h.ready();
  assert.equal(h.$('open').disabled,false);
  assert.equal(h.$('new-observation').disabled,false);
  assert.equal(h.$('target-fields').disabled,false);
  assert.match(h.$('availability').textContent,/TM is unavailable.*design, preview and download JSON/);
  h.$('title').value='Offline plan';h.$('dish').value='dish003';
  await h.$('target-form').emit('submit');
  assert.match(h.$('targets').innerHTML,/M1/);
  await h.$('save').emit('click');
  assert.equal(JSON.parse([...h.storage.values()][0]).title,'Offline plan');
  await h.selectTarget(0);await h.ready();
  assert.ok(h.calls.some(c=>c.path.startsWith('altitude?')));
  await h.$('preview').emit('click');
  assert.equal(h.$('json').hidden,false);assert.equal(h.$('download').disabled,false);
  assert.equal(h.$('submit').disabled,true);
  await h.$('submit').emit('click');
  assert.equal(h.calls.some(c=>c.path==='submit'),false);
  assert.match(h.$('message').textContent,/TM is unavailable/);
});

test('old offset drafts default to five seconds and reject non-positive lead times', async () => {
  const target = {...defaults(), pointing:'OFFSET_SCAN', source:'solar'};
  delete target.lead_seconds;
  const h = harness({draft:{version:1,title:'Old sweep',dsh_id:'dish003',targets:[target]}});
  await h.ready();
  await h.rowAction('Edit',0);
  assert.equal(h.fields.get('lead_seconds').value,'5');
  h.fields.get('lead_seconds').value='0';
  await h.$('target-form').emit('submit');
  assert.match(h.$('message').textContent,/lead time greater than zero/);
});

test('sample rate uses MHz, rejects 6000, and preserves old drafts for correction', async () => {
  const h = harness(); await h.ready();
  h.$('title').value='Test'; h.$('dish').value='dish003';
  h.fields.get('sample_rate').value='6000'; await h.$('target-form').emit('submit');
  assert.match(h.$('message').textContent,/6000 MHz.*100 MHz/);
  h.fields.get('sample_rate').value='6'; await h.$('target-form').emit('submit');
  await h.rowAction('Edit',0); assert.equal(h.fields.get('sample_rate').value,'6');
  await h.$('target-form').emit('submit'); await h.$('preview').emit('click');
  assert.equal(h.calls.at(-1).body.targets[0].config.sample_rate,6000000);

  const target = defaults(); target.config.sample_rate=6000000000;
  const old = harness({draft:{version:1,title:'Old draft',dsh_id:'dish003',targets:[target]}}); await old.ready();
  assert.match(old.$('targets').innerHTML,/sample 6000 MHz/);
  await old.$('preview').emit('click');
  assert.match(old.$('json-message').textContent,/Target 1.*6000 MHz.*100 MHz/);
  assert.equal(old.calls.filter(c => c.path==='preview').length,0);
  await old.$('submit').emit('click');
  await old.rowAction('Edit',0); old.fields.get('sample_rate').value='6';
  await old.$('target-form').emit('submit'); await old.$('submit').emit('click');
  assert.equal(old.calls.at(-1).path,'submit');
  assert.equal(old.calls.at(-1).body.targets[0].config.sample_rate,6000000);
});

test('JSON preview always opens and explains missing inputs and API errors', async () => {
  const h = harness(); await h.ready();
  assert.equal(h.$('preview').disabled,false);
  await h.$('preview').emit('click');
  assert.equal(h.$('json-dialog').open,true);
  assert.match(h.$('json-message').textContent,/observation title/);
  assert.equal(h.calls.filter(c => c.path === 'preview').length,0);
  h.$('title').value='Test';h.$('dish').value='dish003';
  await h.$('preview').emit('click');
  assert.match(h.$('json-message').textContent,/Add at least one target/);
  await h.$('json-close').emit('click'); assert.equal(h.$('json-dialog').open,false);
  const failed = harness({failure:{status:400,code:'invalid_request'}}); await failed.ready();
  failed.$('title').value='Test';failed.$('dish').value='dish003';await failed.$('target-form').emit('submit');
  await failed.$('preview').emit('click');
  assert.equal(failed.$('json-dialog').open,true);assert.match(failed.$('json-message').textContent,/Not confirmed/);
  assert.equal(failed.$('json').hidden,true);assert.equal(failed.$('download').disabled,true);
});

test('compact icons, target selection, time inspection and dish changes', async () => {
  const h = harness(); await h.ready();h.$('title').value='Test';h.$('dish').value='dish003';
  await h.$('target-form').emit('submit');
  assert.match(h.$('targets').innerHTML,/title="Copy target"><svg/);
  assert.match(h.$('targets').innerHTML,/data-action="Up"[^>]*data-boundary="true"/);
  await h.$('targets').emit('click',{target:{closest:selector => selector === '[data-action]' ? null : {dataset:{viewTarget:'0'}}}});
  await h.ready();
  assert.match(h.calls.at(-1).path,/altitude\?dsh_id=dish003&source=messier/);
  assert.equal(h.$('altitude-plot').hidden,false);
  assert.match(h.$('altitude-readout').textContent,/target 20.0°/);
  assert.match(h.$('altitude-stats').textContent,/60.0°/);
  await h.$('altitude-plot').emit('keydown',{key:'ArrowRight'});
  assert.match(h.$('altitude-readout').textContent,/target 60.0°/);
  await h.$('dish').emit('input');await h.ready();
  assert.equal(h.calls.filter(c => c.path.startsWith('altitude?')).length,2);
  await h.rowAction('Remove',0);
  assert.equal(h.$('altitude-plot').hidden,true);
});

test('clicking targets edits immediately, preserves changes and follows reordered targets', async () => {
  const h = harness(); await h.ready();h.$('title').value='Test';h.$('dish').value='dish003';
  h.fields.get('gain').value='20'; await h.$('target-form').emit('submit');
  h.fields.get('gain').value='30'; await h.$('target-form').emit('submit');
  await h.selectTarget(0); await h.ready();
  assert.equal(h.fields.get('gain').value,'20');assert.equal(h.$('add').textContent,'Update target');
  assert.equal(h.$('cancel').hidden,false);assert.equal(h.$('altitude-plot').hidden,false);
  await h.$('preview').emit('click');assert.equal(h.calls.at(-1).path,'preview');
  await h.$('json-close').emit('click');
  h.fields.get('gain').value='25';await h.$('target-form').emit('input',{target:{name:'gain'}});
  assert.equal(h.$('submit').disabled,true);
  await h.selectTarget(0);assert.equal(h.fields.get('gain').value,'25');
  await h.selectTarget(1);assert.equal(h.fields.get('gain').value,'25');
  assert.match(h.$('message').textContent,/Update target or Cancel edit/);
  await h.$('target-form').emit('submit');
  await h.selectTarget(1);assert.equal(h.fields.get('gain').value,'30');
  await h.rowAction('Up',1);assert.match(h.$('editor-heading').textContent,/Edit target 1/);
  h.fields.get('gain').value='31';await h.$('target-form').emit('submit');
  await h.$('preview').emit('click');assert.deepEqual(h.calls.at(-1).body.targets.map(t => t.config.gain),[31,25]);
  await h.selectTarget(0);await h.$('new').emit('click');
  assert.equal(h.$('editor-heading').textContent,'Add a target');assert.equal(h.fields.get('gain').value,'AUTO1');
  assert.equal(h.$('altitude-plot').hidden,true);
});

test('chart uses local dates across midnight and escapes target text', () => {
  const html = altitudeSvg({name:'<img src=x>',dsh_id:'dish003',times:['2026-11-30T23:00:00Z','2026-12-01T23:00:00Z'],altitude:[30,31],sun_altitude:[-20,-21]},'Europe/London');
  assert.match(html,/&lt;img src=x&gt;/);assert.doesNotMatch(html,/<img src=x>/);
  assert.match(html,/30 Nov/);assert.match(html,/01 Dec/);assert.match(html,/Europe\/London/);
  assert.match(html,/design-chart-horizon/);
});

test('refreshing dish assignments keeps selection and clears obsolete validation errors', async () => {
  const h = harness({failure:{status:400,code:'invalid_request'}});await h.ready();
  h.$('title').value='Test';h.$('dish').value='dish003';await h.$('target-form').emit('submit');
  await h.$('preview').emit('click');assert.match(h.$('message').textContent,/Not confirmed/);
  await h.$('json-close').emit('click');
  await h.$('refresh').emit('click');
  assert.equal(h.calls.at(-1).path,'options?refresh=1');
  assert.equal(h.$('dish').value,'dish003');assert.match(h.$('message').textContent,/refreshed from saved configuration/);
  assert.match(h.$('targets').innerHTML,/1\. M1/);
  h.$('message').textContent='Previous assignment error';await h.$('dish').emit('input');
  assert.equal(h.$('message').textContent,'');
});

test('open file, choose observation, edit a single five-point position and inject', async () => {
  const point = {...defaults(),source:'icrs',name:'Cygnus A',lon:299.8682,lat:40.7339,pointing:'FIVE_POINT_SCAN',direction:'N',offset:2};
  point.config = {...point.config,sample_rate:6000000,spectral_resolution:128,filter_bank:{_type:'FilterBank',enabled:true,temporal_resolution:2.048}};
  const imported = [{title:'First',dsh_id:'dish003',targets:[defaults()]},
    {title:'Second from disk',description:'Preserve settings',dsh_id:'dish003',targets:[point],settings:{timeout_ms_config:45000}}];
  const h = harness({imported});await h.ready();h.$('title').value='Original';h.$('dish').value='dish003';
  await h.$('target-form').emit('submit');
  h.$('file').files=[{name:'observations.json',size:100,text:async()=>JSON.stringify({_type:'ObsList',obs_list:[]})}];
  await h.$('file').emit('change');
  assert.equal(h.calls.at(-1).path,'import');assert.equal(h.$('import-dialog').open,true);
  assert.equal(h.$('title').value,'Original'); // File selection alone does not replace the current design.
  h.$('import-choices').value='1';await h.$('import-apply').emit('click');
  assert.equal(h.$('title').value,'Second from disk');assert.equal(h.$('import-dialog').open,false);
  assert.match(h.$('count').textContent,/1 scan positions/);assert.match(h.$('targets').innerHTML,/Cygnus A/);
  await h.selectTarget(0);assert.equal(h.fields.get('sample_rate').value,'6');
  assert.equal(h.fields.get('spectral_resolution').value,'128');assert.equal(h.fields.get('direction').value,'N');
  h.fields.get('gain').value='41';await h.$('target-form').emit('submit');
  await h.$('preview').emit('click');
  assert.equal(h.calls.at(-1).body.targets[0].config.gain,41);
  assert.equal(h.calls.at(-1).body.targets[0].config.filter_bank.enabled,true);
  assert.equal(h.calls.at(-1).body.targets[0].direction,'N');
  assert.equal(h.calls.at(-1).body.settings.timeout_ms_config,45000);
  await h.$('submit').emit('click');assert.equal(h.calls.at(-1).path,'submit');
  await h.$('new-observation').emit('click');assert.equal(h.$('title').value,'');assert.equal(h.$('dish').value,'');
  assert.equal(h.$('add').textContent,'Add target');
  await h.$('undo-replace').emit('click');assert.equal(h.$('title').value,'Second from disk');
});

test('invalid files leave the existing observation intact', async () => {
  const h = harness();await h.ready();h.$('title').value='Keep me';h.$('dish').value='dish003';
  await h.$('target-form').emit('submit');
  h.$('file').files=[{name:'bad.json',size:10,text:async()=>'{bad JSON'}];await h.$('file').emit('change');
  assert.match(h.$('import-message').textContent,/not valid JSON/);assert.equal(h.$('title').value,'Keep me');
  assert.equal(h.calls.filter(c=>c.path==='import').length,0);
  h.$('file').files=[{name:'big.json',size:2000000,text:async()=>''}];await h.$('file').emit('change');
  assert.match(h.$('import-message').textContent,/smaller than 1 MiB/);assert.equal(h.$('title').value,'Keep me');
});

test('fixed-dish drift imports keep reference sky coordinates and filterbank output', async () => {
  const target = {...defaults(),pointing:'DRIFT_SCAN',source:'icrs',name:'B0329+54',lon:53.24754,lat:54.5787025};
  target.config = {...target.config,sample_rate:6000000,spectral_resolution:100,filter_bank:{_type:'FilterBank',enabled:true,temporal_resolution:1,gap_mean_duration:1,dtype:'uint8'}};
  const h = harness({imported:[{title:'Pulsar drift',dsh_id:'dish003',targets:[target]}]});await h.ready();
  h.$('file').files=[{name:'pulsar.json',size:100,text:async()=>'{}'}];await h.$('file').emit('change');
  await h.$('import-apply').emit('click');await h.selectTarget(0);
  assert.equal(h.fields.get('source').value,'icrs');assert.equal(h.fields.get('lon').value,'53.24754');
  assert.match(h.$('source-info').textContent,/do not command tracking/);
  await h.$('target-form').emit('submit');await h.$('preview').emit('click');
  const sent = h.calls.at(-1).body.targets[0];
  assert.equal(sent.config.filter_bank.dtype,'uint8');assert.equal(sent.name,'B0329+54');
  assert.equal(sent.source,'icrs');
  const fixed = {...defaults(),pointing:'DRIFT_SCAN',source:'fixed'};
  assert.equal(validateTarget(fixed),fixed);
});

test('filterbank controls add, edit, disable and remove per-target settings', async () => {
  const h = harness();await h.ready();h.$('title').value='Filterbank';h.$('dish').value='dish003';
  assert.equal(h.fields.get('fb_mode').value,'none');assert.equal(h.$('filterbank-inputs').hidden,true);
  await h.choose('fb_mode','enabled');
  assert.equal(h.$('filterbank-inputs').hidden,false);
  assert.equal(h.fields.get('fb_temporal').value,'2'); // Compatible default for 2.048 MHz / 4096 channels.
  h.fields.get('fb_temporal').value='4';h.fields.get('fb_gap').value='12.5';h.fields.get('fb_dtype').value='uint16';
  h.fields.get('fb_bandwidth').value='1.024';h.fields.get('fb_center').value='1420.4';
  await h.$('target-form').emit('submit');await h.$('preview').emit('click');
  let fb = h.calls.at(-1).body.targets[0].config.filter_bank;
  assert.deepEqual(fb,{_type:'FilterBank',enabled:true,temporal_resolution:4,gap_mean_duration:12.5,dtype:'uint16',sub_bandwidth:1024000,sub_center_freq:1420400000});
  await h.rowAction('Copy',0);await h.selectTarget(1);
  assert.equal(h.fields.get('fb_bandwidth').value,'1.024');
  await h.choose('fb_mode','disabled');h.fields.get('fb_dtype').value='float64';
  await h.$('target-form').emit('submit');await h.$('preview').emit('click');
  fb = h.calls.at(-1).body.targets[1].config.filter_bank;
  assert.equal(fb.enabled,false);assert.equal(fb.dtype,'float64');assert.equal(fb.temporal_resolution,4);
  assert.equal(h.calls.at(-1).body.targets[0].config.filter_bank.dtype,'uint16');
  await h.selectTarget(1);await h.choose('fb_mode','none');
  await h.$('target-form').emit('submit');await h.$('preview').emit('click');
  assert.equal(h.calls.at(-1).body.targets[1].config.filter_bank,undefined);
});

test('imported filterbank values are visible and invalid combinations can be loaded for editing', async () => {
  const target = defaults();target.config.filter_bank={_type:'FilterBank',enabled:true,temporal_resolution:1,gap_mean_duration:1,dtype:'uint8'};
  const h = harness({imported:[{title:'Legacy',dsh_id:'dish003',targets:[target]}]});await h.ready();
  h.$('file').files=[{name:'legacy.json',size:10,text:async()=>'{}'}];await h.$('file').emit('change');await h.$('import-apply').emit('click');
  await h.selectTarget(0);
  assert.equal(h.fields.get('fb_mode').value,'enabled');assert.equal(h.fields.get('fb_temporal').value,'1');
  assert.equal(h.fields.get('fb_dtype').value,'uint8');assert.equal(h.$('filterbank-inputs').hidden,false);
  await h.$('target-form').emit('submit');assert.match(h.$('message').textContent,/compatible FFT/);
  h.fields.get('fb_temporal').value='2';h.fields.get('fb_gap').value='5';h.fields.get('fb_dtype').value='float32';
  await h.$('target-form').emit('submit');await h.$('preview').emit('click');
  assert.equal(h.calls.at(-1).body.targets[0].config.filter_bank.temporal_resolution,2);
  assert.equal(h.calls.at(-1).body.targets[0].config.filter_bank.gap_mean_duration,5);
});

test('unknown outcomes block duplicate submission and viewers cannot submit', async () => {
  const h = harness({failure:{code:'outcome_unknown',status:502,obs_id:'ODT-uncertain'}}); await h.ready();
  h.$('title').value='Test';h.$('dish').value='dish003'; await h.$('target-form').emit('submit');
  await h.$('submit').emit('click'); await h.$('submit').emit('click');
  assert.equal(h.calls.filter(c => c.path === 'submit').length,1);
  assert.match(h.$('message').textContent,/ODT-uncertain/); assert.equal(h.$('submit').disabled,true);
  const viewer = harness({readOnly:true});await viewer.ready();viewer.$('title').value='Test';viewer.$('dish').value='dish003';await viewer.$('target-form').emit('submit');
  assert.equal(viewer.$('submit').disabled,true);
});
