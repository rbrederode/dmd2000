const test = require('node:test');
const assert = require('node:assert/strict');
const {init, inputTime, timestamp} = require('../../ui/frontend_prototype/ost.js');

class Element {
  constructor() {
    this.listeners={}; this.value=''; this.hidden=false; this.disabled=false; this.checked=false;
    this.options=[]; this.files=[]; this.classes=new Set();
    this.classList={toggle:(key,on)=>on?this.classes.add(key):this.classes.delete(key)};
  }
  set innerHTML(html) {
    this.html=html;
    if (html.includes('<option')) {
      this.options=[...html.matchAll(/<option value="([^"]*)"/g)].map(m=>({value:m[1]}));
      this.value=this.options[0]?.value || '';
    }
  }
  get innerHTML() {return this.html || '';}
  addEventListener(name,fn) {(this.listeners[name] ||= []).push(fn);}
  async emit(name,event={}) {for(const fn of this.listeners[name]||[]) await fn({preventDefault(){},...event});}
  setAttribute(name,value) {this[name]=value;}
  reportValidity() {return true;}
  focus() {}
  showModal() {this.open=true;}
  close() {this.open=false;}
}

function harness(edit=true, dishes=[{dsh_id:'dish003',short_desc:'Test dish'}]) {
  const elements=new Map(), fields=new Map(), calls=[], events={};
  const get=id=>{if(!elements.has(id))elements.set(id,new Element());return elements.get(id);};
  const field=name=>{if(!fields.has(name))fields.set(name,new Element());return fields.get(name);};
  const form=get('ost-form');form.elements={namedItem:field};
  form.reset=()=>{for(const f of fields.values())f.value='';field('type').value='BOOKING';};
  const doc={getElementById:get};
  const win={location:{hash:''},DmdSession:{can_edit:edit},confirm:()=>true,addEventListener:(name,fn)=>events[name]=fn};
  const start='2090-02-01T13:00:00+00:00', end='2090-02-01T14:00:00+00:00';
  const booking={id:'a'.repeat(32),title:'Solar <test>',dsh_id:'dish003',type:'BOOKING',owner:'alice',
    start,end,status:'BOOKED',revision:2,has_observation:true,observation:{_type:'ObsModel',obs_id:'OST-'+'a'.repeat(32)},
    history:[{action:'CREATED',timestamp:start,actor:'alice'}]};
  let reject=false;
  async function api(resource,method='GET',body,profile) {
    calls.push({resource,method,body,profile});
    if(method!=='GET') {
      if(reject)throw new Error('Booking changed; refresh before saving');
      return {booking};
    }
    if(resource==='settings')return {environment:'test',now:'2090-02-01T00:15:00+00:00',bookable_start:'2090-02-01T01:00:00+00:00',horizon_end:'2090-08-01T00:15:00+00:00',profile:'local',dishes};
    if(resource.startsWith('calendar?')) {
      const dish=new URLSearchParams(resource.split('?')[1]).get('dsh_id');
      return {reservations:!dish||dish===booking.dsh_id?[booking]:[],slots:dishes.filter(d=>!dish||d.dsh_id===dish).flatMap(d=>[
        {start,end,dsh_id:d.dsh_id,available:d.dsh_id!==booking.dsh_id,reservation_ids:d.dsh_id===booking.dsh_id?[booking.id]:[]},
        {start:end,end:'2090-02-01T15:00:00+00:00',dsh_id:d.dsh_id,available:true,reservation_ids:[]}])};
    }
    if(resource==='bookings/'+booking.id)return {booking};
    throw new Error('Unexpected '+resource);
  }
  const ost=init(doc,win,api);
  const clickBooking=()=>get('ost-workspace').emit('click',{target:{closest:selector=>selector==='[data-ost-booking]'?{dataset:{ostBooking:booking.id}}:null}});
  return {get:id=>get('ost-'+id),field,calls,win,events,ost,booking,clickBooking,reject:()=>reject=true};
}

test('calendar renders availability, escapes titles, and keeps every API call outside TM',async()=>{
  const h=harness();await h.ost.load();
  assert.match(h.get('calendar').innerHTML,/Solar &lt;test&gt;/);
  assert.match(h.get('calendar').innerHTML,/is-available/);
  assert.equal(h.get('environment').textContent,'test');
  assert.match(h.calls[1].resource,/dsh_id=dish003/);
  assert.equal(h.calls[1].profile,'local');
  assert.equal(h.calls.some(c=>c.resource.includes('telescope')),false);
  h.ost.state.calendar.reservations=[];
  h.ost.state.calendar.slots[0].shared_reservations=[{dig_id:'dig001',dsh_id:'dish001'}];
  await h.get('show-cancelled').emit('change');
  assert.match(h.get('calendar').innerHTML,/>dig001 reserved by dish001<\/span>/);
  assert.match(h.get('calendar').innerHTML,/title="dish003 · dig001 reserved by dish001"/);
  assert.doesNotMatch(h.get('calendar').innerHTML,/Shared resource reserved/);
  assert.match(h.get('reservations').innerHTML,/No reservations for this dish/);
});

test('All dishes shows simultaneous availability and bookings and keeps each slot tied to its dish',async()=>{
  const h=harness(true,[{dsh_id:'dish001'},{dsh_id:'dish003'}]);
  await h.ost.load();
  assert.match(h.get('dish').innerHTML,/>All dishes<\/option>/);
  h.get('dish').value='';await h.get('dish').emit('change');
  assert.equal(new URLSearchParams(h.calls.at(-1).resource.split('?')[1]).has('dsh_id'),false);
  assert.match(h.get('calendar').innerHTML,/<strong>dish001<\/strong><span>Available/);
  assert.match(h.get('calendar').innerHTML,/<strong>dish003<\/strong><span>Solar &lt;test&gt;/);
  assert.match(h.get('reservations').innerHTML,/<td>dish003<\/td>/);
  const slot=h.ost.state.calendar.slots[0];
  slot.available=false;slot.reservation_ids=[h.booking.id];
  slot.shared_reservations=[{dig_id:'dig003',dsh_id:'dish003'}];
  await h.get('show-cancelled').emit('change');
  assert.match(h.get('calendar').innerHTML,/<strong>dish001<\/strong><span>dig003 reserved by dish003/);
  assert.equal((h.get('calendar').innerHTML.match(/data-ost-booking=/g)||[]).length,1);
  await h.ost.load();assert.equal(h.get('dish').value,'');
  await h.get('workspace').emit('click',{target:{closest:selector=>selector==='[data-ost-start]'?
    {dataset:{ostStart:String(Date.parse(h.booking.end)),ostDish:'dish003'}}:null}});
  assert.equal(h.field('dsh_id').value,'dish003');
  assert.equal(h.field('start').value,'2090-02-01T14:00');
  h.field('dsh_id').value='dish001';await h.field('dsh_id').emit('change');
  assert.equal(h.get('dish').value,'');
  h.field('dsh_id').value='dish003';await h.field('dsh_id').emit('change');
  h.field('title').value='New reservation';await h.get('form').emit('submit');
  assert.equal(h.calls.find(c=>c.method==='POST').body.dsh_id,'dish003');
  assert.equal(h.get('dish').value,'');
});

test('new reservations submit UTC hours with the selected profile',async()=>{
  const h=harness();await h.ost.load();await h.get('new').emit('click');
  assert.equal(h.get('dialog').open,true);
  h.field('title').value='Reserve time';
  h.field('start').value='2090-02-02T13:00';h.field('end').value='2090-02-02T15:00';
  await h.get('form').emit('submit');
  const post=h.calls.find(c=>c.method==='POST');
  assert.deepEqual(post.body,{title:'Reserve time',dsh_id:'dish003',type:'BOOKING',start:'2090-02-02T13:00:00Z',end:'2090-02-02T15:00:00Z'});
  assert.equal(post.profile,'local');assert.equal(h.get('dialog').open,false);
});

test('execution links select the booking date and dish and open its details in Schedule',async()=>{
  const h=harness(true,[{dsh_id:'dish001'},{dsh_id:'dish003'}]);
  let navigated;
  h.win.DmdNavigate=view=>{navigated=view;h.events['dmd:view']({detail:view});};
  await h.ost.revealBooking(h.booking.id);
  assert.equal(navigated,'schedule');
  assert.equal(h.get('date').value,'2090-02-01');
  assert.equal(h.get('dish').value,'dish003');
  assert.equal(h.get('dialog').open,true);
  assert.equal(h.field('title').value,h.booking.title);
  assert.match(h.get('booking-meta').textContent,/Observation ID: OST-aaaa/);
  assert.equal(h.calls.filter(c=>c.resource.startsWith('calendar?')).length,1);
});

test('changing the reservation dish refreshes its calendar without losing the draft or selection',async()=>{
  const h=harness(true,[{dsh_id:'dish001'},{dsh_id:'dish003'}]);
  await h.ost.load();await h.get('new').emit('click');
  assert.equal(h.field('dsh_id').value,'dish001');
  assert.doesNotMatch(h.get('calendar').innerHTML,/Solar &lt;test&gt;/);
  h.field('title').value='Keep this draft';
  const start=h.field('start').value,end=h.field('end').value;
  h.field('dsh_id').value='dish003';await h.field('dsh_id').emit('change');
  assert.equal(h.get('dish').value,'dish003');
  assert.equal(h.field('dsh_id').value,'dish003');
  assert.match(h.calls.at(-1).resource,/dsh_id=dish003/);
  assert.match(h.get('calendar').innerHTML,/Solar &lt;test&gt;/);
  assert.equal(h.field('title').value,'Keep this draft');
  assert.equal(h.field('start').value,start);assert.equal(h.field('end').value,end);
  assert.equal(h.get('dialog').open,true);
  assert.match(h.get('form-message').textContent,/availability for dish003/);
  await h.get('form').emit('submit');
  assert.equal(h.calls.find(c=>c.method==='POST').body.dsh_id,'dish003');
});

test('edit retains attached definitions and conflict errors keep edits open',async()=>{
  const h=harness();await h.ost.load();await h.clickBooking();
  assert.equal(h.field('title').value,h.booking.title);
  assert.equal(h.get('download').hidden,false);
  h.field('title').value='Changed';h.reject();await h.get('form').emit('submit');
  assert.equal(h.get('dialog').open,true);
  assert.equal(h.field('title').value,'Changed');
  assert.match(h.get('form-message').textContent,/Booking changed/);
  const patch=h.calls.find(c=>c.method==='PATCH');
  assert.equal(patch.body.revision,2);assert.equal('observation' in patch.body,false);
});

test('removing definitions and cancelling reservations use revisions',async()=>{
  const h=harness();await h.ost.load();await h.clickBooking();
  await h.get('remove-definition').emit('click');await h.get('form').emit('submit');
  assert.equal(h.calls.find(c=>c.method==='PATCH').body.observation,null);
  await h.clickBooking();await h.get('cancel').emit('click');
  const cancel=h.calls.find(c=>c.resource.endsWith('/cancel'));
  assert.deepEqual(cancel.body,{revision:2});
});

test('viewers can inspect bookings but cannot create, edit or cancel',async()=>{
  const h=harness(false);await h.ost.load();
  assert.equal(h.get('new').disabled,true);
  await h.get('new').emit('click');assert.equal(h.get('dialog').open,undefined);
  await h.clickBooking();assert.equal(h.get('fields').disabled,true);
  await h.get('form').emit('submit');await h.get('cancel').emit('click');
  assert.equal(h.calls.some(c=>c.method!=='GET'),false);
});

test('UTC date formatting is independent of machine timezone',()=>{
  assert.equal(inputTime('2090-02-01T14:00:00+01:00'),'2090-02-01T13:00');
  assert.equal(timestamp('2090-02-01T14:00:00+01:00'),'2090-02-01 13:00');
});
