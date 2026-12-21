/* Persistent OST calendar. All date inputs represent UTC, regardless of host timezone. */
(function () {
  const HOUR = 3600000, DAY = 24 * HOUR;
  const escape = value => String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
  const iso = value => new Date(value).toISOString();
  const inputTime = value => iso(value).slice(0, 16);
  const timestamp = value => iso(value).slice(0, 16).replace('T', ' ');
  const duration = seconds => [Math.floor(seconds/3600), Math.floor(seconds/60)%60, seconds%60]
    .map(part => String(part).padStart(2,'0')).join(':');

  function reservationStatus(booking) {
    if (booking.status === 'CANCELLED') return 'Cancelled';
    if (['COMPLETE', 'ABORTED', 'FAULT'].includes(booking.execution_status)) return booking.execution_status;
    if (!booking.window_ended) return 'Booked';
    return booking.has_observation ? 'Window ended · execution unconfirmed' : 'Window ended';
  }

  function statusCell(booking) {
    const text = reservationStatus(booking);
    if (text === 'COMPLETE') return '<span class="zk-chip is-live">COMPLETE</span>';
    if (text === 'ABORTED' || text === 'FAULT') return `<span class="zk-chip is-bad">${text}</span>`;
    return escape(text);
  }

  async function requestApi(resource, method = 'GET', body, profile) {
    const headers = {Accept: 'application/json'};
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (profile) headers['X-Config-Profile'] = profile;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 16000);
    try {
      const response = await fetch('/api/web/ost/' + resource, {method, headers, cache:'no-store',
        body: body === undefined ? undefined : JSON.stringify(body), signal:controller.signal});
      const result = await response.json();
      if (!response.ok || result.status !== 'success') throw new Error(result.message || 'OST request failed');
      return result.payload;
    } catch (error) {
      if (error.name === 'AbortError' || error instanceof TypeError) throw new Error('Could not confirm the request. Refresh the calendar before retrying a change.');
      throw error;
    } finally { clearTimeout(timer); }
  }

  function init(doc, win, api = requestApi) {
    const $ = id => doc.getElementById('ost-' + id);
    if (!$('workspace')) return;
    const form = $('form'), field = name => form.elements.namedItem(name);
    const state = {settings:null, calendar:null, booking:null, observation:undefined, filename:null, busy:false, revealing:false};
    const canEdit = () => win.DmdSession?.can_edit === true;
    const editable = () => canEdit() && (!state.booking || (state.booking.status === 'BOOKED' && Date.parse(state.booking.start) > Date.now()));
    const message = (text, error=false, target='message') => {
      $(target).textContent = text;
      $(target).classList.toggle('is-error', error);
      $(target).setAttribute('role', error ? 'alert' : 'status');
    };
    function controls() {
      $('workspace').setAttribute('aria-busy', String(state.busy));
      $('refresh').disabled = state.busy;
      for (const id of ['prev','next','today','date','dish']) $(id).disabled = state.busy || !state.settings;
      $('new').disabled = state.busy || !canEdit() || !state.settings?.dishes.length;
      $('fields').disabled = state.busy || !editable();
      $('save').disabled = state.busy || !editable();
      $('cancel').disabled = state.busy || !editable();
      $('close').disabled = state.busy;
      $('file').disabled = state.busy || !editable() || field('type').value === 'MAINTENANCE';
    }
    function render() {
      const calendar = state.calendar;
      if (!calendar) return;
      const base = Date.parse($('date').value + 'T00:00:00Z');
      const allDishes = !$('dish').value;
      const slots = new Map(calendar.slots.map(s => [s.dsh_id + ':' + Date.parse(s.start), s]));
      const reservations = new Map(calendar.reservations.map(r => [r.id,r]));
      const dishIds = allDishes ? [...new Set([...state.settings.dishes.map(d => d.dsh_id),
        ...calendar.reservations.map(r => r.dsh_id)])].sort() : [$('dish').value];
      const dateRange = timestamp(base).slice(0,10) + ' – ' + timestamp(base + 6*DAY).slice(0,10);
      let html = '<caption class="ost-caption">' + escape(allDishes ? 'All dishes' : $('dish').value) + ' · hourly scheduling blocks · UTC<span class="ost-caption-range">' + escape(dateRange) + '</span></caption><thead><tr><th scope="col">UTC</th>';
      for (let day = 0; day < 7; day++) html += '<th scope="col">' + escape(new Date(base + day * DAY).toLocaleDateString('en-GB', {weekday:'short',day:'numeric',month:'short',timeZone:'UTC'})) + '</th>';
      html += '</tr></thead><tbody>';
      for (let hour = 0; hour < 24; hour++) {
        html += '<tr><th scope="row">' + String(hour).padStart(2,'0') + ':00</th>';
        for (let day = 0; day < 7; day++) {
          const time = base + day * DAY + hour * HOUR;
          html += '<td>';
          for (const dishId of dishIds) {
            const slot = slots.get(dishId + ':' + time);
            const reservation = slot ? slot.reservation_ids.map(id => reservations.get(id)).find(r => r?.dsh_id === dishId)
              : calendar.reservations.find(r => r.dsh_id === dishId && r.status === 'BOOKED'
                && Date.parse(r.start) < time + HOUR && Date.parse(r.end) > time);
            const blocked = slot?.reservation_ids.length && !reservation;
            const sharedLabel = slot?.shared_reservations?.map(r => r.dig_id + ' reserved by ' + r.dsh_id).join('; ');
            const label = reservation ? reservation.title : blocked ? sharedLabel || 'Shared resource reserved' : slot?.available ? 'Available' : 'Unavailable';
            const style = reservation ? reservation.type === 'MAINTENANCE' ? 'is-maintenance' : 'is-booked' : blocked ? 'is-shared' : slot?.available ? 'is-available' : 'is-unavailable';
            const action = reservation ? 'data-ost-booking="' + reservation.id + '"' : 'data-ost-start="' + time + '"';
            html += `<button type="button" class="ost-slot ${style}" ${action} data-ost-dish="${escape(dishId)}" aria-label="${escape(timestamp(time) + ' UTC · ' + dishId + ' · ' + label)}" title="${escape(dishId + ' · ' + label)}"${!reservation && (!slot?.available || !canEdit() || state.busy) ? ' disabled' : ''}>${allDishes ? '<strong>' + escape(dishId) + '</strong>' : ''}<span>${escape(label)}</span></button>`;
          }
          html += '</td>';
        }
        html += '</tr>';
      }
      $('calendar').innerHTML = html + '</tbody>';
      const rows = calendar.reservations.filter(r => $('show-cancelled').checked || r.status !== 'CANCELLED');
      $('reservations').innerHTML = rows.map(r => `<tr><td><strong>${escape(r.title)}</strong><small>${escape(({BOOKING:'Observation',MAINTENANCE:'Maintenance'})[r.type] || r.type)}</small></td><td>${escape(r.dsh_id)}</td><td>${escape(timestamp(r.start))}</td><td>${escape(timestamp(r.end))}</td><td>${escape(r.owner)}</td><td>${r.has_observation ? 'Assigned' : '—'}</td><td>${statusCell(r)}</td><td><button class="zk-btn is-sm" type="button" data-ost-booking="${r.id}">Details</button></td></tr>`).join('') || '<tr><td colspan="8" class="zk-muted">' + (allDishes ? 'No reservations this week.' : 'No reservations for this dish this week.') + '</td></tr>';
    }
    async function load(requestedDish) {
      if (state.busy) return;
      state.busy = true; controls();
      try {
        const selected = typeof requestedDish === 'string' ? requestedDish : $('dish').value;
        const retainAllDishes = !!state.settings && selected === '';
        const reservationDish = field('dsh_id').value;
        state.settings = await api('settings');
        $('environment').textContent = state.settings.environment;
        const options = state.settings.dishes.map(d => `<option value="${escape(d.dsh_id)}">${escape(d.dsh_id + (d.short_desc ? ' · ' + d.short_desc : ''))}</option>`).join('');
        $('dish').innerHTML = options + '<option value="">All dishes</option>';
        field('dsh_id').innerHTML = options;
        if (state.settings.dishes.some(d => d.dsh_id === selected)) $('dish').value = selected;
        if (retainAllDishes) $('dish').value = '';
        if (typeof requestedDish === 'string' && !state.settings.dishes.some(d => d.dsh_id === requestedDish)) $('dish').value = '';
        if (state.settings.dishes.some(d => d.dsh_id === reservationDish)) field('dsh_id').value = reservationDish;
        if (!$('date').value) $('date').value = state.settings.now.slice(0,10);
        $('horizon').textContent = 'Bookable from ' + timestamp(state.settings.bookable_start) + ' to ' + timestamp(state.settings.horizon_end) + ' UTC. Dish configuration: ' + state.settings.profile + '. Bookings are shared across configuration profiles.';
        const start = $('date').value + 'T00:00:00Z';
        const query = new URLSearchParams({start, end:iso(Date.parse(start) + 7*DAY)});
        if ($('dish').value) query.set('dsh_id', $('dish').value);
        state.calendar = await api('calendar?' + query, 'GET', undefined, state.settings.profile);
        message('Calendar updated. Select an available hour or open a reservation.');
      } catch (error) {
        state.calendar = null;
        $('calendar').innerHTML = '<caption>Calendar unavailable. Refresh to try again.</caption>';
        $('reservations').innerHTML = '<tr><td colspan="8">Calendar unavailable.</td></tr>';
        message(error.message, true);
      } finally { state.busy = false; render(); controls(); }
    }
    let estimateRequest = 0;
    async function estimate() {
      const id = ++estimateRequest;
      const box = $('estimate');
      const observation = state.observation === undefined ? state.booking?.source_observation : state.observation;
      box.hidden = !observation || !editable() || field('type').value === 'MAINTENANCE';
      if (box.hidden) return;
      const start = field('start').value + ':00Z', end = field('end').value + ':00Z';
      if (!(Date.parse(start) < Date.parse(end))) {
        box.textContent = 'Select a valid UTC interval to estimate the duration.';
        return;
      }
      box.textContent = 'Estimating duration…';
      try {
        const result = await api('estimate', 'POST', {observation, start, end, dsh_id:field('dsh_id').value}, state.settings.profile);
        if (id !== estimateRequest) return;
        const {integration, slew, overhead, total, margin, rotation_speed, warnings} = result;
        const rows = [['Integration (including LOAD)',integration], ['Slewing outside LOAD',slew], ['Other overheads',overhead]];
        box.innerHTML = `<strong>Estimated duration ${duration(total)}</strong>
          <dl>${rows.map(([label,value]) => `<dt>${label}</dt><dd>${duration(value)}</dd>`).join('')}</dl>
          <strong class="${margin < 0 ? 'is-error' : ''}">${margin < 0 ? 'Overrun' : 'Booking margin'} ${duration(Math.abs(margin))}</strong>
          <p class="zk-muted">${rotation_speed ? 'From stow at ' + escape(rotation_speed) + '°/s' : 'Fixed dish'} · HH:MM:SS</p>
          ${warnings.map(w => `<p class="is-error">${escape(w)}</p>`).join('')}`;
      } catch (error) {
        if (id === estimateRequest) box.textContent = error.message;
      }
    }
    function definitionLabel() {
      const assigned = state.observation !== undefined ? state.observation !== null : state.booking?.has_observation;
      const filename = state.observation === undefined ? state.booking?.source_filename : state.filename;
      const title = state.booking?.observation?.title;
      $('definition').textContent = !assigned ? 'No definition assigned. You can attach one later.'
        : filename ? (state.observation === undefined ? 'Original filename · ' : 'Selected file · ') + filename
        : (title || 'Observation definition assigned') + ' · Original filename unavailable';
      $('file-label').textContent = assigned ? 'Replace definition' : 'Observation definition (optional)';
      $('remove-definition').hidden = !assigned;
      estimate();
    }
    function openNew(start, dishId) {
      if (!canEdit() || !state.settings || state.busy) return;
      state.booking = null; state.observation = undefined;
      form.reset(); field('dsh_id').value = dishId || $('dish').value || state.settings.dishes[0]?.dsh_id || '';
      const time = start ?? Math.max(Date.parse(state.settings.bookable_start), Math.ceil(Date.now()/HOUR)*HOUR);
      field('start').value = inputTime(time); field('end').value = inputTime(time + HOUR);
      $('dialog-title').textContent = 'New reservation';
      $('cancel').hidden = true; $('download').hidden = true; $('history').hidden = true;
      $('booking-meta').textContent = state.settings.environment + ' · all times UTC';
      message('',false,'form-message'); definitionLabel(); controls(); $('dialog').showModal(); field('title').focus();
    }
    async function openBooking(identifier) {
      if (state.busy) return;
      state.busy = true; controls();
      try {
        const {booking} = await api('bookings/' + identifier);
        state.booking = booking; state.observation = undefined;
        form.reset();
        if (![...field('dsh_id').options].some(o => o.value === booking.dsh_id)) field('dsh_id').add(new Option(booking.dsh_id, booking.dsh_id));
        for (const name of ['title','dsh_id','type']) field(name).value = booking[name];
        for (const name of ['start','end']) field(name).value = inputTime(booking[name]);
        $('dialog-title').textContent = 'Reservation details';
        $('cancel').hidden = !editable();
        $('download').hidden = !booking.has_observation;
        $('booking-meta').textContent = 'Owner: ' + booking.owner + ' · ' + reservationStatus(booking) + ' · revision ' + booking.revision
          + (booking.observation?.obs_id ? ' · Observation ID: ' + booking.observation.obs_id : '');
        $('history').hidden = false;
        $('history-list').innerHTML = booking.history.map(h => `<li>${escape(timestamp(h.timestamp))} UTC · ${escape(h.action)} · ${escape(h.actor)}</li>`).join('');
        message(editable() ? '' : 'This reservation is read only.', false, 'form-message');
        definitionLabel(); $('dialog').showModal();
      } catch (error) { message(error.message, true); }
      finally { state.busy = false; controls(); }
    }
    async function revealBooking(identifier) {
      if (state.busy || state.revealing) return;
      state.revealing = true;
      try {
        const {booking} = await api('bookings/' + identifier);
        $('date').value = iso(booking.start).slice(0,10);
        await load(booking.dsh_id);
        win.DmdNavigate?.('schedule');
        if (state.calendar) await openBooking(identifier);
      } catch (error) {
        win.DmdNavigate?.('schedule');
        message(error.message, true);
      } finally { state.revealing = false; }
    }
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (state.busy || !editable() || !form.reportValidity()) return;
      const body = Object.fromEntries(['title','dsh_id','type'].map(name => [name, field(name).value]));
      for (const name of ['start','end']) body[name] = field(name).value + ':00Z';
      if (state.observation !== undefined) body.observation = state.observation;
      if (state.observation) body.source_filename = state.filename;
      if (state.booking) body.revision = state.booking.revision;
      state.busy = true; controls();
      try {
        await api('bookings' + (state.booking ? '/' + state.booking.id : ''), state.booking ? 'PATCH' : 'POST', body, state.settings.profile);
        $('dialog').close(); state.busy = false; await load();
      } catch (error) { message(error.message, true, 'form-message'); }
      finally { state.busy = false; controls(); }
    });
    $('cancel').addEventListener('click', async () => {
      if (state.busy || !editable() || !win.confirm('Cancel this reservation and release its time?')) return;
      state.busy = true; controls();
      try {
        await api('bookings/' + state.booking.id + '/cancel','POST',{revision:state.booking.revision});
        $('dialog').close(); state.busy = false; await load();
      } catch (error) { message(error.message,true,'form-message'); }
      finally { state.busy = false; controls(); }
    });
    $('file').addEventListener('change', async () => {
      const file = $('file').files[0];
      if (!file) return;
      state.busy = true; controls();
      try {
        if (file.size > 900000) throw new Error('Choose a JSON definition smaller than 900 KB.');
        state.observation = JSON.parse(await file.text());
        if (!state.observation || typeof state.observation !== 'object') throw new Error('Choose an observation JSON object or list.');
        state.filename = file.name;
        message('Loaded ' + file.name + '. Save to validate and assign it.',false,'form-message');
      } catch (error) { state.observation = undefined; message(error.message,true,'form-message'); }
      finally { state.busy = false; definitionLabel(); controls(); }
    });
    $('remove-definition').addEventListener('click', () => { state.observation = null; $('file').value=''; definitionLabel(); });
    field('type').addEventListener('change', () => {
      if (field('type').value === 'MAINTENANCE') { state.observation = null; $('file').value=''; }
      definitionLabel(); controls();
    });
    $('download').addEventListener('click', () => {
      if (!state.booking?.observation) return;
      const url = URL.createObjectURL(new Blob([JSON.stringify(state.booking.observation,null,2)],{type:'application/json'}));
      const link = doc.createElement('a'); link.href=url; link.download=state.booking.observation.obs_id + '.json'; link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    });
    $('close').addEventListener('click', () => { if (!state.busy) $('dialog').close(); });
    $('dialog').addEventListener('cancel', event => { if (state.busy) event.preventDefault(); });
    $('new').addEventListener('click', () => openNew());
    $('workspace').addEventListener('click', event => {
      const booking = event.target.closest('[data-ost-booking]');
      const slot = event.target.closest('[data-ost-start]');
      if (booking) return openBooking(booking.dataset.ostBooking);
      else if (slot && !slot.disabled) return openNew(Number(slot.dataset.ostStart), slot.dataset.ostDish);
    });
    $('refresh').addEventListener('click', load);
    $('dish').addEventListener('change', load); $('date').addEventListener('change', load);
    for (const name of ['start','end','dsh_id']) field(name).addEventListener('change', estimate);
    field('dsh_id').addEventListener('change', async () => {
      if (state.busy) return;
      const selected = field('dsh_id').value;
      if (!$('dish').value) {
        message('Calendar shows all dishes, including ' + selected + '.', false, 'form-message');
        return;
      }
      $('dish').value = selected;
      await load();
      message(state.calendar ? 'Calendar now shows availability for ' + selected + '.'
        : 'Could not refresh availability for ' + selected + '. Close this form and refresh before booking.',
        !state.calendar, 'form-message');
    });
    $('show-cancelled').addEventListener('change', render);
    for (const [id, offset] of [['prev',-7],['next',7]]) $(id).addEventListener('click', () => {
      const date = $('date').value || state.settings?.now.slice(0,10) || iso(Date.now()).slice(0,10);
      $('date').value = iso(Date.parse(date + 'T00:00:00Z') + offset*DAY).slice(0,10); load();
    });
    $('today').addEventListener('click', () => { $('date').value = iso(Date.now()).slice(0,10); load(); });
    win.addEventListener('dmd:view', event => { if (event.detail === 'schedule' && !state.busy && !state.revealing) load(); });
    win.addEventListener('dmd:session', () => { controls(); render(); });
    if (win.location.hash === '#schedule') load();
    controls();
    return {load,state,revealBooking};
  }
  if (typeof module !== 'undefined' && module.exports) module.exports = {init, inputTime, timestamp};
  if (typeof document !== 'undefined') window.DmdOst = init(document, window);
})();
