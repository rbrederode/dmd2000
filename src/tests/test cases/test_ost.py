"""OST persists bookings without TM and serializes competing reservations."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from obs.ost import OSTStore, OSTError, horizon

SRC = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 1, 31, 12, 15, tzinfo=timezone.utc)
DISHES = [dict(dsh_id='dish003', dig_id='dig003', driver_type='MD01', latitude=53.2,
               longitude=-2.3, height=80, diameter=3, fd_ratio=2)]


@pytest.fixture
def store(tmp_path):
    return OSTStore(tmp_path / 'ost.sqlite', clock=lambda: NOW)


def data(**changes):
    return dict(title='Solar observation', dsh_id='dish003',
                start='2026-02-01T13:00:00Z', end='2026-02-01T14:00:00Z', **changes)


def test_persistence_shared_profiles_and_isolated_environments(store):
    saved = store.save(data(), DISHES, 'operator')
    reopened = OSTStore(store.path, clock=lambda: NOW)
    assert reopened.get(saved['id'])['owner'] == 'operator'
    assert reopened.get(saved['id'])['history'][0]['action'] == 'CREATED'
    testing = OSTStore(store.path, 'test', clock=lambda: NOW)
    testing.save(data(), DISHES, 'tester')
    with pytest.raises(OSTError, match='not found'):
        testing.get(saved['id'])
    assert store.path.stat().st_mode & 0o777 == 0o600


def test_atomic_conflicts_and_adjacent_blocks(store):
    def reserve(_):
        try:
            return store.save(data(), DISHES, 'operator')['id']
        except OSTError as error:
            return error.code
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(reserve, range(4)))
    assert results.count('booking_conflict') == 3
    adjacent = data()
    adjacent.update(start='2026-02-01T14:00:00Z', end='2026-02-01T16:00:00Z')
    assert store.save(adjacent, DISHES, 'operator')['status'] == 'BOOKED'


def test_shared_digitiser_and_maintenance_exclude_availability(store):
    store.save(data(type='MAINTENANCE'), DISHES, 'operator')
    peer = dict(DISHES[0], dsh_id='dish004')
    booking = data()
    booking['dsh_id'] = 'dish004'
    with pytest.raises(OSTError) as caught:
        store.save(booking, [peer], 'operator')
    assert caught.value.code == 'booking_conflict'
    assert 'Shared digitiser dig003 (booked by dish003)' in str(caught.value)
    calendar = store.calendar('2026-02-01T12:00:00Z', '2026-02-01T15:00:00Z', [peer], 'dish004')
    assert [slot['available'] for slot in calendar['slots']] == [True, False, True]
    assert calendar['slots'][1]['shared_reservations'] == [{'dig_id':'dig003', 'dsh_id':'dish003'}]
    assert calendar['reservations'] == []  # The selected dish has no bookings of its own.


@pytest.mark.parametrize('shared_digitiser', [False, True])
def test_book_exact_gap_between_reservations(store, shared_digitiser):
    peer = dict(DISHES[0], dsh_id='dish004') if shared_digitiser else DISHES[0]
    for start, end in [('16:00', '17:00'), ('18:00', '19:00')]:
        booking = data()
        booking.update(start=f'2026-02-01T{start}:00Z', end=f'2026-02-01T{end}:00Z')
        store.save(booking, DISHES, 'alice')
    calendar = store.calendar('2026-02-01T16:00:00Z', '2026-02-01T19:00:00Z', [peer], peer['dsh_id'])
    assert [slot['available'] for slot in calendar['slots']] == [False, True, False]
    booking = data()
    booking.update(dsh_id=peer['dsh_id'], start='2026-02-01T17:00:00Z', end='2026-02-01T18:00:00Z')
    assert store.save(booking, [peer], 'bob')['status'] == 'BOOKED'


def test_available_on_one_dish_does_not_imply_available_on_another(store):
    booking = data()
    store.save(booking, DISHES, 'alice')
    other = dict(DISHES[0], dsh_id='dish001', dig_id='dig001')
    calendar = store.calendar(booking['start'], booking['end'], [other], other['dsh_id'])
    assert calendar['slots'][0]['available']
    with pytest.raises(OSTError) as caught:
        store.save(booking, DISHES, 'bob')
    assert 'Dish dish003' in str(caught.value)
    assert 'Solar observation' in str(caught.value)
    assert '2026-02-01 13:00 to 2026-02-01 14:00 UTC' in str(caught.value)


@pytest.mark.parametrize('changes', [
    {'start':'2026-01-31T12:00:00Z'}, {'start':'2026-02-01T13:01:00Z'},
    {'start':'2026-02-01T13:00:00'}, {'end':'2026-08-01T14:00:00Z'},
    {'end':'2026-02-01T13:00:00Z'}, {'dsh_id':'absent'}, {'title':''},
    {'type':'INVALID'}, {'end':None}, {'owner':'spoof'},
])
def test_invalid_bookings(store, changes):
    booking = data()
    booking.update(changes)
    with pytest.raises(OSTError):
        store.save(booking, DISHES, 'operator')


def test_horizon_calendar_months_and_utc_alignment(store):
    assert horizon(datetime(2026, 8, 31, tzinfo=timezone.utc)) == datetime(2027, 2, 28, tzinfo=timezone.utc)
    assert store.settings()['bookable_start'] == '2026-01-31T13:00:00+00:00'
    booking = data()
    booking.update(start='2026-02-01T14:00:00+01:00', end='2026-02-01T15:00:00+01:00')
    assert store.save(booking, DISHES, 'operator')['start'] == '2026-02-01T13:00:00+00:00'
    with pytest.raises(OSTError):
        store.calendar('2026-02-01T00:00:00Z', '2026-04-01T00:00:00Z', DISHES)


def test_revisions_cancellation_and_history(store):
    saved = store.save(data(), DISHES, 'alice')
    with pytest.raises(OSTError) as caught:
        store.save({'title':'Changed'}, DISHES, 'bob', saved['id'])
    assert caught.value.status == 428
    updated = store.save({'title':'Changed', 'revision':1}, DISHES, 'bob', saved['id'])
    assert updated['owner'] == 'alice' and updated['revision'] == 2
    with pytest.raises(OSTError) as caught:
        store.cancel(saved['id'], 1, 'bob')
    assert caught.value.code == 'version_conflict'
    cancelled = store.cancel(saved['id'], 2, 'bob')
    assert cancelled['status'] == 'CANCELLED'
    assert [h['action'] for h in store.get(saved['id'])['history']] == ['CREATED','UPDATED','CANCELLED']
    assert store.save(data(), DISHES, 'charlie')['status'] == 'BOOKED'


def test_elapsed_bookings_are_preserved_without_inventing_execution_outcomes(store):
    saved = store.save(data(), DISHES, 'alice')
    store.clock = lambda: NOW + timedelta(days=3)
    elapsed = store.get(saved['id'])
    assert elapsed['window_ended'] and elapsed['status'] == 'BOOKED'
    with pytest.raises(OSTError) as caught:
        store.cancel(saved['id'], 1, 'alice')
    assert caught.value.code == 'booking_closed'


def definition():
    return json.loads((SRC / 'config/rotation/obs_solar_drive_1min.json').read_text())


def test_snapshot_validation_reschedule_and_remove(store):
    source = definition()
    original = deepcopy(source)
    saved = store.save(data(observation=source), DISHES, 'alice')
    snapshot = saved['observation']
    assert source == original
    assert snapshot['obs_id'] == 'OST-2026-02-01T130000Z-dish003-' + saved['id'][:8]
    assert snapshot['booking_id'] == saved['id']
    assert snapshot['scheduling_block_start']['value'] == saved['start']
    assert snapshot['scheduling_block_end']['value'] == saved['end']
    assert snapshot['obs_state']['value'] == 'EMPTY'
    assert all(item['obs_id'] == snapshot['obs_id'] for item in snapshot['target_configs'] + snapshot['targets'])
    assert saved['source_observation'] == original
    updated = store.save({'revision':1, 'start':'2026-02-02T13:00:00Z', 'end':'2026-02-02T14:00:00Z'}, DISHES, 'alice', saved['id'])
    assert updated['observation']['scheduling_block_start']['value'] == updated['start']
    assert updated['observation']['obs_id'] == 'OST-2026-02-02T130000Z-dish003-' + saved['id'][:8]
    removed = store.save({'revision':2, 'observation':None}, DISHES, 'alice', saved['id'])
    assert not removed['has_observation']


@pytest.mark.parametrize('bad', ['wrong_dish', 'too_long', 'multiple', 'invalid', 'maintenance'])
def test_reject_bad_observation_assignments(store, bad):
    source = definition()
    booking = data()
    if bad == 'wrong_dish':
        source['dsh_id'] = 'dish999'
    elif bad == 'too_long':
        source['target_configs'][0]['integration_time'] = 3600
    elif bad == 'multiple':
        source = [source, deepcopy(source)]
    elif bad == 'invalid':
        source = {'_type':'ObsModel'}
    elif bad == 'maintenance':
        booking['type'] = 'MAINTENANCE'
    booking['observation'] = source
    with pytest.raises(OSTError):
        store.save(booking, DISHES, 'alice')


@pytest.fixture
def ost_api(monkeypatch, tmp_path):
    monkeypatch.setenv('WEBHOOK_SECRET', 'ost-test-secret')
    monkeypatch.chdir(tmp_path)
    profile = tmp_path / 'profiles/test'
    profile.mkdir(parents=True)
    (profile / 'DishList.json').write_bytes((SRC / 'config/rotation/DishList.json').read_bytes())
    spec = importlib.util.spec_from_file_location('ost_web_under_test', SRC / 'web/web_server.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.app.config.update(TESTING=True, OST_DATABASE=str(tmp_path / 'ost.sqlite'), OST_ENVIRONMENT='testing')
    module.limiter.enabled = False
    module.app.extensions['web_application'] = SimpleNamespace(profile_dir=profile)
    return module.app, module.app.test_client(), {'X-Webhook-Token':'ost-test-secret'}


def test_web_api_without_tm_and_profile_guard(ost_api):
    app, client, headers = ost_api
    assert client.get('/api/ost/settings').status_code == 401
    settings = client.get('/api/ost/settings', headers=headers).json['payload']
    assert settings['execution_enabled'] and settings['environment'] == 'testing'
    start = datetime.fromisoformat(settings['bookable_start']) + timedelta(hours=1)
    booking = data()
    booking.update(dsh_id=settings['dishes'][0]['dsh_id'], start=start.isoformat(), end=(start+timedelta(hours=1)).isoformat())
    stale = client.post('/api/ost/bookings', json=booking, headers={**headers,'X-Config-Profile':'other'})
    assert stale.status_code == 409 and stale.json['code'] == 'profile_changed'
    created = client.post('/api/ost/bookings', json=booking, headers={**headers,'X-OST-Actor':'operator'})
    assert created.status_code == 201, created.json
    identifier = created.json['payload']['booking']['id']
    assert created.json['payload']['booking']['owner'] == 'operator'
    assert client.post('/api/ost/bookings', json=booking, headers=headers).status_code == 409
    calendar = client.get('/api/ost/calendar', query_string={'start':start.isoformat(), 'end':(start+timedelta(hours=2)).isoformat(), 'dsh_id':booking['dsh_id']}, headers=headers)
    assert calendar.status_code == 200 and len(calendar.json['payload']['reservations']) == 1
    assert calendar.json['payload']['slots'][0]['available'] is False
    combined = client.get('/api/ost/calendar', query_string={
        'start':start.isoformat(), 'end':(start+timedelta(hours=2)).isoformat()}, headers=headers)
    assert combined.status_code == 200
    assert {slot['dsh_id'] for slot in combined.json['payload']['slots']} == {d['dsh_id'] for d in settings['dishes']}
    assert combined.json['payload']['reservations'][0]['id'] == identifier
    url = '/api/ost/bookings/' + identifier
    assert client.patch(url, json={'revision':1,'title':'Updated'}, headers=headers).status_code == 200
    assert client.post(url+'/cancel', json={'revision':1}, headers=headers).status_code == 409
    assert client.post(url+'/cancel', json={'revision':2}, headers=headers).status_code == 200
    assert client.get(url,headers=headers).json['payload']['booking']['status'] == 'CANCELLED'
    assert client.get('/api/ost/calendar?start=bad&end=bad',headers=headers).status_code == 400
    assert not list(Path(app.config['OST_DATABASE']).parent.glob('*-obs.json'))


def test_estimate_recalculates_for_booking_and_matches_save(ost_api):
    app, client, headers = ost_api
    start = datetime.fromisoformat(client.get('/api/ost/settings', headers=headers).json['payload']['bookable_start'])
    body = dict(observation=definition(), dsh_id='dish003', start=start.isoformat(),
                end=(start+timedelta(hours=1)).isoformat())
    assert client.post('/api/ost/estimate', json=body).status_code == 401
    result = client.post('/api/ost/estimate', json=body, headers=headers)
    assert result.status_code == 200, result.json
    timing = result.json['payload']
    assert timing['total'] == timing['integration'] + timing['slew'] + timing['overhead']
    assert timing['margin'] == 3600 - timing['total']
    body['observation']['target_configs'][0]['integration_time'] = 3600
    over = client.post('/api/ost/estimate', json=body, headers=headers).json['payload']
    assert over['margin'] < 0
    from sdk.util.format import fmt_duration
    rejected = client.post('/api/ost/bookings', json=dict(body, title='Test'), headers=headers)
    assert rejected.status_code == 400
    assert 'exceeds the booking by ' + fmt_duration(-over['margin']) in rejected.json['message']
    body['end'] = (start+timedelta(hours=2)).isoformat()
    saved = client.post('/api/ost/bookings', json=dict(body, title='Test'), headers=headers)
    assert saved.status_code == 201, saved.json
    assert saved.json['payload']['booking']['observation']['estimated_observation_duration'] == fmt_duration(over['total'])


def test_readable_id_uses_utc_and_follows_dish_assignment(store):
    source = definition()
    booking = data(observation=source)
    booking.update(start='2026-02-01T14:00:00+01:00', end='2026-02-01T15:00:00+01:00')
    saved = store.save(booking, DISHES, 'alice')
    assert saved['observation']['obs_id'] == 'OST-2026-02-01T130000Z-dish003-' + saved['id'][:8]
    source['dsh_id'] = 'dish001'
    moved = store.save(dict(revision=1, dsh_id='dish001', observation=source),
                       [dict(DISHES[0], dsh_id='dish001')], 'alice', saved['id'])
    assert moved['observation']['obs_id'] == 'OST-2026-02-01T130000Z-dish001-' + saved['id'][:8]
    assert moved['observation']['booking_id'] == saved['id']


def test_legacy_id_survives_edit(store):
    saved = store.save(data(observation=definition()), DISHES, 'alice')
    legacy = saved['observation']
    legacy['obs_id'] = 'OST-' + saved['id']
    with store.connection(write=True) as db:
        db.execute('UPDATE ost_reservations SET definition_json=? WHERE id=?', (json.dumps(legacy), saved['id']))
    edited = store.save(dict(revision=1, title='Renamed'), DISHES, 'alice', saved['id'])
    assert edited['observation']['obs_id'] == legacy['obs_id']


def test_short_id_collision_across_environments(store, monkeypatch):
    ids = iter(['12345678' + 'a'*24, '12345678' + 'b'*24])
    monkeypatch.setattr('obs.ost.uuid4', lambda: SimpleNamespace(hex=next(ids)))
    first = store.save(data(observation=definition()), DISHES, 'alice')
    other = OSTStore(store.path, 'secondary', clock=lambda: NOW)
    second = other.save(data(observation=definition()), DISHES, 'alice')
    assert first['observation']['obs_id'].endswith('-12345678')
    assert second['observation']['obs_id'].endswith('-bbbbbbbb')
    edited = other.save(dict(revision=1, title='Other'), DISHES, 'alice', second['id'])
    assert edited['observation']['obs_id'] == second['observation']['obs_id']


def test_definition_filename_persists_through_edits_and_clears_on_removal(store):
    saved = store.save(data(observation=definition(), source_filename='Solar drive 01.json'), DISHES, 'alice')
    identifier = saved['id']
    reopened = OSTStore(store.path, clock=lambda: NOW)
    assert reopened.get(identifier)['source_filename'] == 'Solar drive 01.json'
    moved = reopened.save(dict(revision=1, start='2026-02-02T13:00:00Z', end='2026-02-02T14:00:00Z'),
                          DISHES, 'alice', identifier)
    assert moved['source_filename'] == 'Solar drive 01.json'
    replaced = reopened.save(dict(revision=2, observation=definition(), source_filename='new.json'),
                             DISHES, 'alice', identifier)
    assert replaced['source_filename'] == 'new.json'
    removed = reopened.save(dict(revision=3, observation=None), DISHES, 'alice', identifier)
    assert removed['source_filename'] is None


@pytest.mark.parametrize('name', ['../test.json', r'C:\folder\test.json', '', 'bad\nname.json', 123])
def test_definition_filename_rejects_paths_and_invalid_names(store, name):
    with pytest.raises(OSTError, match='filename'):
        store.save(data(observation=definition(), source_filename=name), DISHES, 'alice')


def test_existing_reservation_upgrade_preserves_source(store):
    saved = store.save(data(observation=definition()), DISHES, 'alice')
    with store.connection(write=True) as db:
        db.execute('ALTER TABLE ost_reservations DROP COLUMN source_filename')
        db.execute('PRAGMA user_version=1')
    restored = store.get(saved['id'])
    assert restored['source_filename'] is None
    assert restored['source_observation'] == saved['source_observation']
    assert restored['observation'] == saved['observation']


def test_calendar_and_details_use_archived_execution_status(ost_api, tmp_path):
    from web.profiles import ProfileManager
    app, client, headers = ost_api
    runtime = app.extensions['web_application']
    runtime.profile_manager = ProfileManager(runtime.profile_dir, str(tmp_path / 'archive'))
    settings = client.get('/api/ost/settings', headers=headers).json['payload']
    start = datetime.fromisoformat(settings['bookable_start']) + timedelta(hours=1)
    interval = dict(start=start.isoformat(), end=(start+timedelta(hours=1)).isoformat())
    response = client.post('/api/ost/bookings', headers=headers, json=dict(
        title='Survey', dsh_id='dish003', observation=definition(), **interval))
    assert response.status_code == 201, response.json
    booking = response.json['payload']['booking']
    obs = booking['observation']

    def check(expected):
        calendar = client.get('/api/ost/calendar', query_string=interval, headers=headers).json['payload']
        details = client.get('/api/ost/bookings/' + booking['id'], headers=headers).json['payload']['booking']
        row, = calendar['reservations']
        assert 'observation' not in row and 'source_observation' not in row
        assert row['status'] == details['status'] == 'BOOKED'
        assert row.get('execution_status') == details.get('execution_status') == expected
        assert any(not slot['available'] for slot in calendar['slots'] if slot['dsh_id'] == 'dish003')

    check(None)
    archive = tmp_path / 'archive' / 'survey'
    archive.mkdir(parents=True)
    path = archive / (obs['obs_id'] + '-obs.json')
    path.write_text('{incomplete')
    check(None)
    obs['obs_state'] = {'value': 'ABORTED'}
    path.write_text(json.dumps(dict(obs, booking_id='other')))
    check(None)
    path.write_text(json.dumps(obs))
    check('ABORTED')
    obs['obs_state'] = 9
    path.write_text(json.dumps(obs))
    check('FAULT')
    obs['obs_state'] = {'value':'IDLE'}
    obs['tgt_idx'] = len(obs['target_configs'])
    path.write_text(json.dumps(obs))
    check('COMPLETE')
