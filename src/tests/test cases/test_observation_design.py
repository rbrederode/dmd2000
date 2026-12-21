"""Designs must round-trip through the models and reach ODT without live I/O."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest
import requests

from sdk.models.oda import ObsList
from ui import obs_design as designer
from ui.opt_service import create_app

DISH = dict(dsh_id='dish003', dig_id='dig003', diameter=3, fd_ratio=2,
            latitude=53.23409, longitude=-2.305533, height=100)
NOW = datetime(2026, 11, 30, 14, tzinfo=timezone.utc)


def target(mode='SIDEREAL_TRACK', source='messier'):
    return dict(pointing=mode, source=source, catalogue_id='M82', body='Sun', lon=201.7, lat=16.27,
                offset=2 if mode == 'FIVE_POINT_SCAN' else -6, rate=.2, angle=90,
                config=dict(feed_type='H3T_1420', gain='AUTO1', center_freq=1420400000,
                            bandwidth=1000000, sample_rate=2048000, integration_time=60, spectral_resolution=4096))


def design(*targets):
    return dict(title='Pointing test', description='Compare peaks on each sweep', dsh_id='dish003', targets=list(targets or [target()]))


def test_all_modes_expand_roundtrip_and_schedule_now():
    entries = [target(), target('NON_SIDEREAL_TRACK', 'solar'), target('OFFSET_SCAN', 'solar'),
               target('FIVE_POINT_SCAN'), target('DRIFT_SCAN', 'altaz'), target(source='galactic')]
    raw, timing = designer.plan_observation(design(*entries), [DISH], NOW)
    obs = ObsList.from_data(raw, now=NOW).obs_list[0]
    assert obs.title == 'Pointing test' and obs.description == 'Compare peaks on each sweep'
    assert obs.scheduling_block_start == NOW
    assert len(obs.targets) == len(obs.target_configs) == 10
    assert [p.scan.direction for p in obs.targets[3:8]] == ['C', 'N', 'S', 'E', 'W']
    assert obs.targets[0].sky_coord.ra.deg == pytest.approx(148.9697083)
    assert obs.targets[1].id == 'Sun'
    assert obs.targets[2].scan.start is None
    assert obs.targets[2].scan.rate == .2
    assert obs.targets[2].scan.lead_seconds == 5.0
    assert obs.targets[8].altaz == {'alt':16.27, 'az':201.7}
    assert obs.targets[9].sky_coord.frame.name == 'galactic'
    assert timing['integration'] == 600
    assert timing['slew'] == obs.estimated_slewing_time > 0
    assert (obs.scheduling_block_end - NOW).total_seconds() == timing['total']
    assert timing['total'] == 600 + timing['slew'] + timing['overhead']
    assert all(t.obs_id == obs.obs_id and t.tgt_idx == i for i,t in enumerate(obs.targets))
    assert all(c.obs_id == obs.obs_id and c.tgt_idx == i for i,c in enumerate(obs.target_configs))
    assert obs.latitude == DISH['latitude']


def test_frequency_coverage_and_per_scan_rounding_are_in_window():
    entry = target()
    entry['config'].update(bandwidth=4000000, integration_time=61)
    obs = designer.build_observation(design(entry), [DISH], NOW)['obs_list'][0]
    # Four frequency settings, each two 31-second integrations.
    assert obs['total_integration_time'] == 248
    assert obs['target_configs'][0]['center_freq'] == 1420400000


@pytest.mark.parametrize('change', [
    {'source':'altaz'}, {'source':'solar'}, {'pointing':'NON_SIDEREAL_TRACK'},
    {'pointing':'DRIFT_SCAN'}, {'source':'icrs', 'lat':91}, {'source':'icrs', 'lon':float('nan')},
    {'pointing':'FIVE_POINT_SCAN', 'offset':0}, {'pointing':'OFFSET_SCAN', 'rate':float('inf')},
    {'pointing':'OFFSET_SCAN', 'lead_seconds':0}, {'pointing':'OFFSET_SCAN', 'lead_seconds':True},
])
def test_incompatible_sources_and_invalid_coordinates_rejected(change):
    entry = target(); entry.update(change)
    with pytest.raises(ValueError):
        designer.build_observation(design(entry), [DISH], NOW)


@pytest.mark.parametrize('field,value', [('sample_rate',0), ('sample_rate',True), ('gain','AUTO!'),
    ('integration_time',-1), ('spectral_resolution',1000.5), ('bandwidth',float('nan')), ('feed_type','missing')])
def test_invalid_receiver_configuration_rejected(field,value):
    entry = target(); entry['config'][field] = value
    with pytest.raises(ValueError):
        designer.build_observation(design(entry), [DISH], NOW)


def test_missing_dish_empty_targets_and_excessive_scan_plan():
    with pytest.raises(ValueError):
        designer.build_observation(design(), [], NOW)
    empty = design(); empty['targets'] = []
    with pytest.raises(ValueError):
        designer.build_observation(empty, [DISH], NOW)
    entry = target(); entry['config'].update(bandwidth=1e9, sample_rate=1)
    with pytest.raises(ValueError, match='10,000'):
        designer.build_observation(design(entry), [DISH], NOW)


def test_sample_rate_errors_use_editor_units_and_target_index():
    entry = target()
    entry['config']['sample_rate'] = 6000 * 1e6
    with pytest.raises(ValueError, match=r'Target 2: sample rate \(6000 MHz\).*100 MHz'):
        designer.build_observation(design(target(), entry), [DISH], NOW)
    entry['config']['sample_rate'] = 6e6
    obs = designer.build_observation(design(entry), [DISH], NOW)['obs_list'][0]
    assert obs['target_configs'][0]['sample_rate'] == 6000000


def test_catalogue_complete_offline_and_identification_note():
    catalogue = json.loads(designer.CATALOGUE.read_text())
    assert [t['id'] for t in catalogue['targets']] == [f'M{i}' for i in range(1,111)]
    assert catalogue['targets'][101]['note']


def test_altitude_circumpolar_limits_and_dish_location():
    from astropy.utils import iers
    auto_download = iers.conf.auto_download
    result = designer.altitude_forecast(target(), DISH, NOW)
    assert len(result['times']) == 289
    assert result['times'][0] == NOW.isoformat()
    assert result['times'][-1] == '2026-12-01T14:00:00+00:00'
    # M82 is circumpolar at this site: extrema follow lat +/- polar distance.
    assert min(result['altitude']) == pytest.approx(53.23409 + 69.68 - 90, abs=.3)
    assert max(result['altitude']) == pytest.approx(90 - abs(53.23409 - 69.68), abs=.3)
    equator = designer.altitude_forecast(target(), dict(DISH, latitude=0), NOW)
    assert max(equator['altitude']) < 21
    assert iers.conf.auto_download == auto_download


def test_altitude_fixed_direction_sun_and_galactic_coordinates():
    import numpy as np
    import astropy.units as u
    from astropy.coordinates import SkyCoord
    fixed = designer.altitude_forecast(dict(source='altaz',lon=30,lat=42), DISH, NOW)
    assert fixed['fixed'] and fixed['altitude'] == [42]*289
    assert max(fixed['sun_altitude']) - min(fixed['sun_altitude']) > 60
    solar = designer.altitude_forecast(dict(source='solar',body='Sun'), DISH, NOW)
    assert solar['altitude'] == solar['sun_altitude']
    galactic = designer.altitude_forecast(dict(source='galactic',lon=123,lat=45), DISH, NOW)
    coord = SkyCoord(l=123*u.deg,b=45*u.deg,frame='galactic').icrs
    icrs = designer.altitude_forecast(dict(source='icrs',lon=coord.ra.deg,lat=coord.dec.deg), DISH, NOW)
    assert np.allclose(galactic['altitude'],icrs['altitude'],atol=.00002)


@pytest.mark.parametrize('entry', [dict(source='messier',catalogue_id='missing'),dict(source='solar',body='bad'),
    dict(source='icrs',lon=float('nan'),lat=0),dict(source='altaz',lon=0,lat=91)])
def test_altitude_rejects_invalid_target(entry):
    with pytest.raises(ValueError):
        designer.altitude_forecast(entry, DISH, NOW)


@pytest.fixture
def console(tmp_path, monkeypatch):
    app = create_app([tmp_path], tmp_path / 'cache', web_token='test-secret')
    app.testing = True
    calls = []
    def forward(method,url,**kwargs):
        calls.append((method,url,kwargs))
        data = {'status':'success', 'payload':{'telescope_model':{'dsh_mgr':{'dish_store':{'dish_list':[DISH]}}, 'dig_store':{'dig_list':[]}}}}
        if url.endswith('/api/dishes'):
            data = {'status':'success', 'payload':{'profile':'test', 'dishes':[DISH]}}
        if method == 'POST': data = {'status':'success', 'message':'Observation accepted', 'request_id':'test-id'}
        return SimpleNamespace(status_code=200, json=lambda: data)
    monkeypatch.setattr(designer.requests, 'request', forward)
    yield app.test_client(), calls
    app.extensions['opt_jobs'].close()


def test_options_preview_and_submit_use_existing_odt_protocol(console):
    client,calls = console
    assert len(client.get('/api/design/options').json['payload']['catalogue']['targets']) == 110
    preview = client.post('/api/design/preview', json=design())
    assert preview.status_code == 200
    assert not any(c[0] == 'POST' for c in calls)
    sent = client.post('/api/design/submit', json=design())
    assert sent.json['status'] == 'success' and sent.json['request_id'] == 'test-id'
    method,url,kwargs = calls[-1]
    assert method == 'POST' and url.endswith('/webhook')
    assert kwargs['headers'] == {'X-Webhook-Token':'test-secret'}
    assert kwargs['json']['event'] == 'alston-rt.ui.odt'
    assert kwargs['json']['message']['obs_list'][0]['obs_id'] == sent.json['obs_id']
    assert 'test-secret' not in sent.text
    assert preview.json['payload']['obs_list'][0]['obs_id'] != sent.json['obs_id']


@pytest.mark.parametrize('stale_dishes', [[], [dict(DISH,dig_id=None)]])
def test_selected_dish_is_checked_against_fresh_tm_snapshot_before_rejection(console,monkeypatch,stale_dishes):
    client,calls = console
    original = designer.requests.request
    def stale(method,url,**kwargs):
        result = original(method,url,**kwargs)
        if method == 'GET' and not kwargs.get('params',{}).get('refresh'):
            return SimpleNamespace(status_code=200,json=lambda: {'status':'success','payload':{
                'telescope_model':{'dsh_mgr':{'dish_store':{'dish_list':stale_dishes}}}}})
        return result
    monkeypatch.setattr(designer.requests,'request',stale)
    response = client.post('/api/design/submit',json=design())
    assert response.status_code == 200
    assert calls[-1][2]['json']['message']['obs_list'][0]['dsh_id'] == 'dish003'
    assert [call[0] for call in calls] == ['GET','GET','POST']
    assert calls[-2][2]['params'] == {'refresh':'1'}


def test_refresh_dishes_requests_current_tm_model(console):
    client,calls = console
    result = client.get('/api/design/options?refresh=1')
    assert result.status_code == 200
    assert result.headers['Cache-Control'] == 'no-store'
    assert calls[-1][2]['params'] == {'refresh':'1'}


@pytest.mark.parametrize('tm_payload', [None, {'tm_connected':False}, {'tm_connected':True,'stale':True}])
def test_design_preview_import_and_altitude_work_without_tm_but_submit_is_rejected(console, monkeypatch, tm_payload):
    client, calls = console
    original = designer.requests.request
    def unavailable(method, url, **kwargs):
        if url.endswith('/api/telescope/model'):
            calls.append((method,url,kwargs))
            if tm_payload is None:
                return SimpleNamespace(status_code=503,json=lambda:{'status':'error','message':'TM not connected'})
            return SimpleNamespace(status_code=200,json=lambda:{'status':'success','payload':{
                **tm_payload,'telescope_model':{'dsh_mgr':{'dish_store':{'dish_list':[DISH]}}}}})
        return original(method,url,**kwargs)
    monkeypatch.setattr(designer.requests,'request',unavailable)
    options = client.get('/api/design/options')
    assert options.status_code == 200 and options.json['payload']['tm_connected'] is False
    assert options.json['payload']['dishes'] == [DISH]
    calls.clear()
    preview = client.post('/api/design/preview',json=design())
    assert preview.status_code == 200
    loaded = client.post('/api/design/import',json={'definition':preview.json['payload']})
    assert loaded.status_code == 200 and loaded.json['payload']['observations'][0]['dsh_id'] == 'dish003'
    altitude = client.get('/api/design/altitude',query_string={'dsh_id':'dish003','source':'solar','body':'Sun'})
    assert altitude.status_code == 200 and len(altitude.json['payload']['times']) == 289
    assert all(call[1].endswith('/api/dishes') for call in calls)
    rejected = client.post('/api/design/submit',json=design())
    assert rejected.status_code == 503 and rejected.json['code'] == 'not_connected'
    assert not any(call[0] == 'POST' for call in calls)


def test_missing_selection_missing_dish_and_missing_assignment_are_distinct():
    missing = design(); missing.pop('dsh_id')
    with pytest.raises(ValueError,match='Select a dish for'):
        designer.build_observation(missing,[DISH],NOW)
    with pytest.raises(ValueError,match='dish003 is absent'):
        designer.build_observation(design(),[],NOW)
    with pytest.raises(ValueError,match='Dish dish003 has no digitiser assigned'):
        designer.build_observation(design(),[dict(DISH,dig_id=None)],NOW)


def test_import_existing_definition_files_preserves_point_order_and_receiver_settings():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for relative in ['config/local/obs_solar.json','config/rotation/obs_cygnus_5pointscan.json']:
        raw = json.loads((root/relative).read_text())
        original = json.dumps(raw,sort_keys=True)
        loaded = designer.import_definition(raw,NOW)[0]
        assert json.dumps(raw,sort_keys=True) == original
        rebuilt = designer.build_observation(loaded,[dict(DISH,dsh_id=loaded['dsh_id'])],NOW)['obs_list'][0]
        from obs.inject import replace_now_tokens
        expected = ObsList.from_data(replace_now_tokens(raw,NOW),now=NOW).obs_list[0]
        expected.determine_scans()
        expanded = expected.to_dict()
        assert len(rebuilt['targets']) == len(expanded['targets'])
        assert [t.get('scan',{}).get('direction') for t in rebuilt['targets']] == [t.get('scan',{}).get('direction') for t in expanded['targets']]
        assert [c['gain'] for c in rebuilt['target_configs']] == [c['gain'] for c in expanded['target_configs']]
        assert [c['sample_rate'] for c in rebuilt['target_configs']] == [c['sample_rate'] for c in expanded['target_configs']]
        assert rebuilt['obs_id'] != raw['obs_id']
        assert rebuilt['obs_state']['value'] == 'EMPTY'
        assert rebuilt['target_scans'] == []
        assert rebuilt['scheduling_block_start']['value'] == NOW.isoformat()


def test_import_definition_with_negative_integer_scan_offset(console):
    from pathlib import Path
    client,calls = console
    path = Path(__file__).resolve().parents[2]/'config/rotation/obs_solar_drive_1min.json'
    definition = json.loads(path.read_text())
    for point in definition['targets']:
        if point['pointing']['value'] == 'OFFSET_SCAN':
            point['scan'].update(offset=-6,angle=90,lead_seconds=7.25)
    result = client.post('/api/design/import',json={'definition':definition})
    assert result.status_code == 200,result.json
    design = result.json['payload']['observations'][0]
    offsets = [point for point in design['targets'] if point['pointing'] == 'OFFSET_SCAN']
    assert offsets and all(point['offset'] == -6 for point in offsets)
    assert all(point['lead_seconds'] == 7.25 for point in offsets)
    rebuilt = designer.build_observation(design,[dict(DISH,dsh_id=design['dsh_id'])],NOW)['obs_list'][0]
    assert all(point['scan']['offset'] == -6 for point in rebuilt['targets'] if point['pointing']['value'] == 'OFFSET_SCAN')
    assert all(point['scan']['lead_seconds'] == 7.25 for point in rebuilt['targets'] if point['pointing']['value'] == 'OFFSET_SCAN')
    assert calls == []


def test_import_preserves_extra_settings_filterbank_and_individual_centre_point():
    original = designer.build_observation(design(target('FIVE_POINT_SCAN')), [DISH], NOW)['obs_list'][0]
    original['targets'] = original['targets'][:1];original['target_configs'] = original['target_configs'][:1]
    original['targets'][0]['scan']['offset'] = 0.0
    original['target_configs'][0]['filter_bank'] = {'_type':'FilterBank','enabled':True,'temporal_resolution':10.0}
    original['timeout_ms_config'] = 45000;original['load_calibrators'] = ['saved-load.csv']
    loaded = designer.import_definition({'_type':'ObsList','obs_list':[original]},NOW)[0]
    loaded['title'] = 'Edited imported observation';loaded['targets'][0]['config']['gain'] = 28
    rebuilt = designer.build_observation(loaded,[DISH],NOW)['obs_list'][0]
    assert len(rebuilt['targets']) == 1 and rebuilt['targets'][0]['scan']['direction'] == 'C'
    assert rebuilt['target_configs'][0]['filter_bank']['enabled'] is True
    assert rebuilt['target_configs'][0]['filter_bank']['temporal_resolution'] == 10.0
    assert rebuilt['timeout_ms_config'] == 45000 and rebuilt['load_calibrators'] == ['saved-load.csv']
    assert rebuilt['title'] == 'Edited imported observation'
    assert rebuilt['target_configs'][0]['gain'] == 28


@pytest.mark.parametrize('omit_direction',[False,True])
def test_import_consolidated_five_point_definition_uses_null_or_missing_direction(omit_direction):
    original = designer.build_observation(design(target('FIVE_POINT_SCAN')),[DISH],NOW)['obs_list'][0]
    original['targets'] = original['targets'][:1];original['target_configs'] = original['target_configs'][:1]
    if omit_direction:
        original['targets'][0]['scan'].pop('direction')
    else:
        original['targets'][0]['scan']['direction'] = None
    loaded = designer.import_definition(original,NOW)[0]
    assert len(loaded['targets']) == 1 and loaded['targets'][0]['direction'] == 'ALL'
    rebuilt = designer.build_observation(loaded,[DISH],NOW)['obs_list'][0]
    assert [point['scan']['direction'] for point in rebuilt['targets']] == ['C','N','S','E','W']
    assert [config['integration_time'] for config in rebuilt['target_configs']] == [60]*5


def test_import_api_supports_multiple_observations_without_sending_to_tm(console):
    client,calls = console
    raw = designer.build_observation(design(),[DISH],NOW)['obs_list'][0]
    result = client.post('/api/design/import',json={'definition':[raw,raw]})
    assert result.status_code == 200 and len(result.json['payload']['observations']) == 2
    assert calls == []
    for definition in [{},'not a definition',{'_type':'ObsList','obs_list':[]}]:
        failed = client.post('/api/design/import',json={'definition':definition})
        assert failed.status_code == 400 and failed.json['code'] == 'invalid_definition'
    assert calls == []


def test_import_existing_long_drift_observation_and_nonstandard_fft_size():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    raw = json.loads((root/'config/jodrell/obs_3hr_solar_drift_scan.json').read_text())
    loaded = designer.import_definition(raw,NOW)[0]
    assert len(loaded['targets']) == 179
    entry = target();entry['config']['spectral_resolution'] = 100
    rebuilt = designer.build_observation(design(entry),[DISH],NOW)
    imported = designer.import_definition(rebuilt,NOW)[0]
    assert imported['targets'][0]['config']['spectral_resolution'] == 100


def test_import_uses_the_same_coordinate_precedence_as_the_dish_driver():
    original = designer.build_observation(design(target('DRIFT_SCAN','altaz'),target('NON_SIDEREAL_TRACK','solar')),[DISH],NOW)
    for point in original['obs_list'][0]['targets']:
        point['sky_coord'] = {'_type':'SkyCoord','frame':'icrs','ra':10,'dec':20}
    loaded = designer.import_definition(original,NOW)[0]
    assert loaded['targets'][0]['source'] == 'altaz'
    assert loaded['targets'][0]['lat'] == 16.27
    assert loaded['targets'][1]['source'] == 'solar' and loaded['targets'][1]['body'] == 'Sun'


def test_pulsar_drift_definition_preserves_reference_coordinates_and_filterbank():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    raw = json.loads((root/'config/jodrell/obs_2hr_pulsar_drift_scan_airspy.json').read_text())
    dishes = json.loads((root/'config/jodrell/DishList.json').read_text())['dish_list']
    loaded = designer.import_definition(raw,NOW)[0]
    reference = loaded['targets'][0]
    assert reference['pointing'] == 'DRIFT_SCAN' and reference['source'] == 'icrs'
    assert reference['name'] == 'B0329+54'
    rebuilt = designer.build_observation(loaded,dishes,NOW)['obs_list'][0]
    assert rebuilt['targets'][0]['altaz'] is None
    assert rebuilt['targets'][0]['sky_coord'] == raw['targets'][0]['sky_coord']
    config = rebuilt['target_configs'][0]
    assert config['integration_time'] == 7200 and config['spectral_resolution'] == 100
    for key in ('enabled','temporal_resolution','gap_mean_duration','dtype'):
        assert config['filter_bank'][key] == raw['target_configs'][0]['filter_bank'][key]
    with pytest.raises(ValueError,match='not a fixed DRIFT dish'):
        designer.build_observation(loaded,[dict(dishes[0],driver_type='MD01')],NOW)


def test_drift_without_coordinates_uses_only_fixed_driver_pointing():
    dish = dict(DISH,driver_type={'value':'DRIFT'},driver_config={'alt':75.0,'az':12.0})
    entry = target('DRIFT_SCAN','fixed')
    observation = designer.build_observation(design(entry),[dish],NOW)
    loaded = designer.import_definition(observation,NOW)[0]
    assert loaded['targets'][0]['source'] == 'fixed'
    assert observation['obs_list'][0]['targets'][0]['altaz'] is None
    forecast = designer.altitude_forecast(entry,dish,NOW)
    assert forecast['fixed'] and forecast['altitude'] == [75.0]*289
    with pytest.raises(ValueError,match='not a fixed DRIFT dish'):
        designer.build_observation(design(entry),[dict(dish,driver_type='MD01')],NOW)


def test_editable_filterbank_settings_are_validated_and_preserved_in_the_definition():
    entry = target()
    entry['config']['filter_bank'] = {'_type':'FilterBank','enabled':True,'temporal_resolution':4,
        'gap_mean_duration':12.5,'dtype':'uint16','sub_bandwidth':1024000,'sub_center_freq':1420400000}
    observation = designer.build_observation(design(entry),[DISH],NOW)['obs_list'][0]
    assert observation['target_configs'][0]['filter_bank'] == entry['config']['filter_bank']
    entry['config']['filter_bank']['enabled'] = False
    observation = designer.build_observation(design(entry),[DISH],NOW)['obs_list'][0]
    assert observation['target_configs'][0]['filter_bank']['enabled'] is False
    entry['config'].pop('filter_bank')
    assert designer.build_observation(design(entry),[DISH],NOW)['obs_list'][0]['target_configs'][0]['filter_bank'] is None


@pytest.mark.parametrize('field,value', [('temporal_resolution',0),('temporal_resolution',1001),
    ('gap_mean_duration',-1),('sub_bandwidth',float('nan')),('enabled','true'),('dtype','int8'),
    ('sub_bandwidth',6000000),('sub_center_freq',1500000000)])
def test_invalid_filterbank_settings_are_rejected_before_acquisition(field,value):
    from sdk.util.xbase import XAPIValidationFailed
    entry = target()
    entry['config']['filter_bank'] = dict(_type='FilterBank',enabled=True,temporal_resolution=2,gap_mean_duration=1,dtype='uint8')
    entry['config']['filter_bank'][field] = value
    with pytest.raises((ValueError,XAPIValidationFailed)):
        designer.build_observation(design(entry),[DISH],NOW)


def test_filterbank_fft_and_each_frequency_capture_band_are_validated():
    entry = target()
    entry['config']['filter_bank'] = dict(_type='FilterBank',enabled=True,temporal_resolution=1,dtype='uint8')
    with pytest.raises(ValueError,match='compatible FFT'):
        designer.build_observation(design(entry),[DISH],NOW)
    entry['config']['filter_bank'].update(temporal_resolution=2,sub_bandwidth=1024000,sub_center_freq=1420400000)
    entry['config']['bandwidth'] = 4000000
    with pytest.raises(ValueError,match='does not fit within scan band'):
        designer.build_observation(design(entry),[DISH],NOW)


def test_altitude_api_is_read_only_and_uses_server_dish_location(console):
    client,calls = console
    result = client.get('/api/design/altitude',query_string={'dsh_id':'dish003','source':'messier','catalogue_id':'M82'})
    assert result.status_code == 200
    assert result.json['payload']['latitude'] == DISH['latitude']
    assert len(result.json['payload']['altitude']) == 289
    assert calls and all(call[0] == 'GET' for call in calls)
    for query in [dict(dsh_id='dish003',source='icrs',lon='NaN',lat='0'),
                  dict(dsh_id='dish003',source='altaz',lon='bad',lat='0'),dict(dsh_id='missing',source='solar',body='Sun')]:
        assert client.get('/api/design/altitude',query_string=query).status_code == 400


def test_invalid_design_not_forwarded_and_uncertain_result_has_observation_id(console, monkeypatch):
    client,calls = console
    assert client.post('/api/design/submit',json=design(target(source='wrong'))).status_code == 400
    assert not any(c[0] == 'POST' for c in calls)
    original = designer.requests.request
    def disconnect(method,*args,**kwargs):
        if method == 'POST': raise requests.Timeout()
        return original(method,*args,**kwargs)
    monkeypatch.setattr(designer.requests,'request',disconnect)
    result = client.post('/api/design/submit',json=design())
    assert result.status_code == 502 and result.json['code'] == 'outcome_unknown'
    assert result.json['obs_id'].startswith('ODT-')


def test_slew_uses_concurrent_axes_configured_rate_and_load_overlap():
    first = target('DRIFT_SCAN', 'altaz')
    first.update(lat=30, lon=60)
    second = target('DRIFT_SCAN', 'altaz')
    second.update(lat=45, lon=90)
    mount = dict(DISH, driver_config=dict(stow_alt=0, stow_az=0, rotation_speed=1.5))
    _, timing = designer.plan_observation(design(first, second), [mount], NOW)
    assert timing['slew'] == 40 + 20
    assert timing['total'] == 120 + 60 + 10 + 2*5
    first['config']['feed_type'] = 'LOAD'
    _, timing = designer.plan_observation(design(first, second), [mount], NOW)
    assert timing['slew'] == 20  # first move fits completely inside LOAD
    assert timing['total'] == 120 + 20 + 10 + 10 + 5
    mount['driver_config']['rotation_speed'] = 0.5
    _, timing = designer.plan_observation(design(first, second), [mount], NOW)
    assert timing['slew'] == (120-60) + 60
    mount['driver_type'] = 'DRIFT'
    _, timing = designer.plan_observation(design(first, second), [mount], NOW)
    assert timing['slew'] == 0


def test_mount_limits_flip_and_literal_encoder_distance():
    entry = target('DRIFT_SCAN', 'altaz')
    entry.update(lat=60, lon=1)
    config = dict(stow_alt=60, stow_az=359, rotation_speed=1, short_way=True, max_alt=90)
    mount = dict(DISH, driver_config=config)
    def timing():
        return designer.plan_observation(design(entry), [mount], NOW)[1]
    assert timing()['slew'] == 358
    config['max_alt'] = 180
    assert timing()['slew'] == 178
    config['max_alt'] = 45
    assert 'outside mount limits' in timing()['warnings'][0]
    config['rotation_speed'] = 0
    with pytest.raises(ValueError, match='rotation speed'):
        timing()


def test_lead_applies_once_per_sky_sweep_and_rounds_up():
    entry = target('OFFSET_SCAN', 'solar')
    entry['config']['integration_time'] = 120
    entry['lead_seconds'] = 7.25
    _, timing = designer.plan_observation(design(entry), [DISH], NOW)
    assert timing['overhead'] == 10 + 5 + 8
    entry['config']['feed_type'] = 'LOAD'
    _, timing = designer.plan_observation(design(entry), [DISH], NOW)
    entry['lead_seconds'] = 30
    assert designer.plan_observation(design(entry), [DISH], NOW)[1] == timing
