"""Observation design validation and the authenticated console-to-WEB bridge."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import uuid
import threading

import requests
from schema import SchemaError
from flask import jsonify, request

from sdk.models.oda import ObsList
from sdk.models.target import TargetConfig, TargetScanSet, USABLE_BANDWIDTH, MAX_SCAN_DURATION_SEC
from sdk.models.fil import FilterBank
from sdk.util.xbase import XAPIValidationFailed

CATALOGUE = Path(__file__).with_name('frontend_prototype') / 'data' / 'messier.json'
MODES = ('SIDEREAL_TRACK', 'NON_SIDEREAL_TRACK', 'OFFSET_SCAN', 'FIVE_POINT_SCAN', 'DRIFT_SCAN')
BODIES = ('Sun', 'Moon', 'Mercury', 'Venus', 'Mars', 'Jupiter', 'Saturn', 'Uranus', 'Neptune')
FEEDS = ('H3T_1420', 'H7T_1420', 'LF_400', 'LOAD', 'NONE')
_ALTITUDE_LOCK = threading.Lock()
OBS_SETTINGS = ('user_email', 'timeout_ms_scan', 'timeout_ms_config', 'tsys_calibrators', 'gain_calibrators', 'load_calibrators')
MAX_TARGETS = 500


def import_definition(definition, now=None):
    """Convert file definitions to editable designs, without reusing execution state."""
    from obs.inject import replace_now_tokens
    from astropy import units as u
    now = now or datetime.now(timezone.utc)
    observations = ObsList.from_data(replace_now_tokens(deepcopy(definition), now), now=now).obs_list
    if not observations or len(observations) > 100:
        raise ValueError('The file must contain between 1 and 100 observations')
    designs = []
    for obs in observations:
        if not 1 <= len(obs.targets) <= MAX_TARGETS:
            raise ValueError(f'{obs.title}: the designer supports between 1 and {MAX_TARGETS} target entries per observation')
        configs = {c.tgt_idx: c for c in obs.target_configs}
        indices = {t.tgt_idx for t in obs.targets}
        if len(indices) != len(obs.targets) or len(configs) != len(obs.target_configs) or set(configs) != indices:
            raise ValueError(f'{obs.title}: every target must have exactly one matching target configuration')
        raw = obs.to_dict()
        design = {'title': obs.title, 'description': obs.description, 'dsh_id': obs.dsh_id,
                  'settings': {key: raw[key] for key in OBS_SETTINGS}, 'targets': []}
        for target in obs.targets:
            config = configs[target.tgt_idx]
            body = next((body for body in BODIES if body.lower() == str(target.id).lower()),None)
            entry = {'pointing': target.pointing.name, 'name': target.id or '',
                     'config': {key: getattr(config,key) for key in ('gain','center_freq','bandwidth','sample_rate','integration_time','spectral_resolution')}}
            entry['config']['feed_type'] = config.feed_type.name
            entry['config']['filter_bank'] = config.to_dict().get('filter_bank')
            if target.pointing.name == 'DRIFT_SCAN' and target.altaz is not None:
                altaz = target.altaz
                az, alt = (altaz['az'],altaz['alt']) if isinstance(altaz,dict) else (altaz.az,altaz.alt)
                entry.update(source='altaz',lon=float(u.Quantity(az,u.deg).to_value(u.deg)),
                             lat=float(u.Quantity(alt,u.deg).to_value(u.deg)))
            elif target.pointing.name == 'NON_SIDEREAL_TRACK':
                if not body:
                    raise ValueError(f'Target {target.tgt_idx}: choose a supported solar-system body')
                entry.update(source='solar',body=body)
            elif target.sky_coord is not None:
                coord = target.sky_coord
                if coord.frame.name == 'galactic':
                    entry.update(source='galactic',lon=float(coord.l.deg),lat=float(coord.b.deg))
                elif coord.frame.name == 'icrs':
                    entry.update(source='icrs',lon=float(coord.ra.deg),lat=float(coord.dec.deg))
                else:
                    raise ValueError(f'Target {target.tgt_idx}: unsupported coordinate frame {coord.frame.name}')
            elif body:
                entry.update(source='solar',body=body)
            elif target.pointing.name == 'DRIFT_SCAN':
                entry.update(source='fixed')
            else:
                raise ValueError(f'Target {target.tgt_idx}: provide ICRS/Galactic coordinates, a solar-system body, or fixed drift AltAz')
            if target.pointing.name == 'OFFSET_SCAN':
                if target.scan is None:
                    raise ValueError(f'Target {target.tgt_idx}: offset scan parameters are missing')
                entry.update(offset=target.scan.offset, rate=target.scan.rate, angle=target.scan.angle,
                             lead_seconds=target.scan.lead_seconds)
            elif target.pointing.name == 'FIVE_POINT_SCAN':
                if target.scan is None or target.scan.direction not in (None,'C','N','S','E','W'):
                    raise ValueError(f'Target {target.tgt_idx}: five-point scan direction is missing or invalid')
                entry.update(offset=target.scan.offset,direction=target.scan.direction or 'ALL')
            design['targets'].append(entry)
        designs.append(design)
    return designs


def enum(instance, value):
    return {'_type': 'enum.IntEnum', 'instance': instance, 'value': value}


def number(data, key, low, high, *, positive=False, integer=False):
    value = data.get(key)
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
            or not low <= value <= high or (positive and value <= 0)
            or (integer and int(value) != value)):
        raise ValueError(f'{key}: enter a {"whole " if integer else ""}number between {low} and {high}')
    return int(value) if integer else float(value)


def fixed_dish_pointing(dish):
    """Resolve the physical pointing only for a non-steerable DRIFT driver."""
    driver = dish.get('driver_type')
    if isinstance(driver,dict):
        driver = driver.get('value')
    if driver != 'DRIFT':
        raise ValueError(f'Dish {dish["dsh_id"]} is not a fixed DRIFT dish. Select a DRIFT dish or specify fixed AltAz for this drift scan.')
    config = dish.get('driver_config')
    return config if isinstance(config,dict) else {}


def filterbank_settings(value):
    """Validate optional settings before they reach acquisition or export."""
    if value is None:
        return None
    if not isinstance(value,dict) or value.get('_type','FilterBank') != 'FilterBank':
        raise ValueError('Filterbank settings must be a FilterBank object')
    for key,minimum,maximum in [('temporal_resolution',1,1000),('gap_mean_duration',0,1000),
                                ('sub_bandwidth',0,math.inf),('sub_center_freq',0,math.inf)]:
        if value.get(key) is not None:
            number(value,key,minimum,maximum)
    return FilterBank.from_dict(dict(value,_type='FilterBank'))


def validate_filterbank_capture(fb, center, sample_rate, channels):
    """Mirror the recorder's FFT bin constraints without allocating data arrays."""
    sub_center,width = fb.resolve_subband(center,sample_rate)
    samples = max(1,round(sample_rate*(fb.temporal_resolution or 1)/1000))
    bins = max(channels,round(samples*width/sample_rate))
    if bins > samples or bins % channels:
        raise ValueError('Filterbank time resolution, sub-bandwidth and spectral channels do not produce a compatible FFT. '
                         'Increase time resolution or adjust bandwidth/channels.')
    first = samples//2 + round((sub_center-center)/(sample_rate/samples)) - bins//2
    if first < 0 or first+bins > samples:
        raise ValueError('Filterbank FFT bins fall outside the captured band; adjust the sub-band centre or width.')


def altitude_forecast(target, dish, now=None):
    """Geometric target-centre and Sun altitudes, every five minutes for 24h.

    Planning uses bundled Earth-orientation data and the built-in ephemeris,
    so it works without an Internet connection at the observatory.
    """
    import numpy as np
    import astropy.units as u
    from astropy.coordinates import AltAz, EarthLocation, SkyCoord, get_body, get_sun
    from astropy.time import Time
    from astropy.utils import iers
    from sdk.util.convert import datetime_to_utc

    now = datetime_to_utc(now or datetime.now(timezone.utc))
    latitude = number(dish, 'latitude', -90, 90)
    longitude = number(dish, 'longitude', -180, 180)
    height = number({'height': dish.get('height', 0)}, 'height', -500, 10000)
    location = EarthLocation.from_geodetic(longitude * u.deg, latitude * u.deg, height * u.m)
    dates = [now + timedelta(minutes=5*i) for i in range(289)]
    times = Time(dates)
    frame = AltAz(obstime=times, location=location, pressure=0*u.hPa)
    source = target.get('source')
    coordinate, body, fixed = None, None, None
    if source == 'messier':
        obj = next((obj for obj in json.loads(CATALOGUE.read_text())['targets'] if obj['id'] == target.get('catalogue_id')), None)
        if obj is None:
            raise ValueError('Select a Messier target')
        coordinate = SkyCoord(ra=obj['ra']*u.deg, dec=obj['dec']*u.deg, frame='icrs')
        name = obj['id'] + ' · ' + obj['name']
    elif source in ('icrs', 'galactic'):
        lon, lat = number(target, 'lon', 0, 360), number(target, 'lat', -90, 90)
        coordinate = SkyCoord(lon*u.deg, lat*u.deg, frame=source)
        name = f'{source.upper()} {lon:g}°, {lat:g}°'
    elif source == 'solar':
        body = target.get('body')
        if body not in BODIES:
            raise ValueError('Choose a supported solar-system body')
        name = body
    elif source in ('altaz','fixed'):
        if source == 'fixed':
            config = fixed_dish_pointing(dish)
            target = {'lat':config.get('alt'),'lon':config.get('az')}
        fixed = number(target, 'lat', 0, 90)
        azimuth = number(target, 'lon', 0, 360)
        name = f'Fixed AltAz {azimuth:g}°, {fixed:g}°'
    else:
        raise ValueError('Choose a target to plot')
    # Serialize our temporary Astropy config changes between chart requests.
    with _ALTITUDE_LOCK, iers.conf.set_temp('auto_download', False), iers.conf.set_temp('auto_max_age', None):
        sun = get_sun(times).transform_to(frame).alt.deg
        if fixed is not None:
            altitude = np.full(len(dates), fixed)
        elif body == 'Sun':
            altitude = sun.copy()
        elif body:
            altitude = get_body(body.lower(), times, location=location, ephemeris='builtin').transform_to(frame).alt.deg
        else:
            altitude = coordinate.transform_to(frame).alt.deg
    return {'name': name, 'dsh_id': dish['dsh_id'], 'latitude': latitude, 'longitude': longitude,
            'times': [dt.isoformat() for dt in dates], 'altitude': np.round(altitude, 5).tolist(),
            'sun_altitude': np.round(sun, 5).tolist(), 'fixed': fixed is not None,
            'note': 'Geometric altitude; atmospheric refraction excluded. Bundled Earth-orientation data and built-in ephemeris. '
                    + ('Fixed dish direction for a drift scan.' if fixed is not None else 'Target centre shown; scan offsets are excluded.')}


def build_observation(design, dishes, now=None):
    return plan_observation(design, dishes, now)[0]


def plan_observation(design, dishes, now=None):
    """Build a validated ObsList and keep planning details outside the wire model."""
    from astropy.utils import iers
    from obs.duration import estimate_duration
    from sdk.util.format import fmt_duration

    now = now or datetime.now(timezone.utc)
    title = design.get('title', '')
    description = design.get('description', '')
    if not isinstance(title, str) or not title.strip() or len(title) > 255:
        raise ValueError('Enter an observation title (up to 255 characters)')
    if not isinstance(description, str) or len(description) > 10000:
        raise ValueError('Description must be text of up to 10,000 characters')
    dish_id = design.get('dsh_id')
    if not isinstance(dish_id, str) or not dish_id.strip():
        raise ValueError('Select a dish for the observation')
    dish = next((d for d in dishes if d['dsh_id'] == dish_id), None)
    if dish is None:
        raise ValueError(f'Selected dish {dish_id} is absent from the supplied dish configuration. '
                         'Refresh dishes and check the configuration profile.')
    if not dish.get('dig_id'):
        raise ValueError(f'Dish {dish_id} has no digitiser assigned in the dish configuration. '
                         'Check its digitiser assignment and refresh dishes.')
    entries = design.get('targets')
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_TARGETS:
        raise ValueError(f'Add between 1 and {MAX_TARGETS} targets')
    obs_id = f'ODT-{now:%Y-%m-%dT%H%M%SZ}-{dish["dsh_id"]}-{uuid.uuid4().hex[:8]}'
    catalogue = {r['id']: r for r in json.loads(CATALOGUE.read_text())['targets']}
    targets, configs = [], []
    for entry_index, entry in enumerate(entries):
        if not isinstance(entry, dict) or entry.get('pointing') not in MODES:
            raise ValueError('Choose a supported pointing mode for every target')
        mode, source = entry['pointing'], entry.get('source')
        if mode == 'NON_SIDEREAL_TRACK' and source != 'solar':
            raise ValueError('Non-sidereal tracking requires a solar-system body')
        if mode == 'SIDEREAL_TRACK' and source not in ('messier', 'icrs', 'galactic'):
            raise ValueError('Sidereal tracking requires catalogue or sky coordinates')
        if mode == 'DRIFT_SCAN' and source != 'altaz':
            fixed_dish_pointing(dish)
        target = {'_type': 'TargetModel', 'pointing': enum('PointingType', mode)}
        if source == 'messier':
            obj = catalogue.get(entry.get('catalogue_id'))
            if obj is None:
                raise ValueError('Select a Messier target')
            target.update(id=obj['id'], sky_coord={'_type': 'SkyCoord', 'frame': 'icrs', 'ra': obj['ra'], 'dec': obj['dec']})
        elif source in ('icrs', 'galactic'):
            lon = number(entry, 'lon', 0, 360)
            lat = number(entry, 'lat', -90, 90)
            target['sky_coord'] = dict(_type='SkyCoord', frame=source, **({'ra': lon, 'dec': lat} if source == 'icrs' else {'l': lon, 'b': lat}))
        elif source == 'solar':
            if entry.get('body') not in BODIES:
                raise ValueError('Choose a supported solar-system body')
            target['id'] = entry['body']
        elif source == 'altaz' and mode == 'DRIFT_SCAN':
            target['altaz'] = {'alt': number(entry, 'lat', 0, 90), 'az': number(entry, 'lon', 0, 360)}
        elif source == 'fixed' and mode == 'DRIFT_SCAN':
            pass  # Physical pointing comes from the selected dish's DRIFT driver.
        else:
            raise ValueError('Choose a coordinate source compatible with the pointing mode')
        if source in ('icrs','galactic','altaz','fixed') and entry.get('name'):
            if not isinstance(entry['name'],str) or len(entry['name']) > 255:
                raise ValueError('Target name must contain up to 255 characters')
            target['id'] = entry['name']
        config = deepcopy(entry.get('config'))
        if not isinstance(config, dict) or config.get('feed_type') not in FEEDS:
            raise ValueError('Choose a feed for every target')
        gain = config.get('gain')
        if TargetConfig.is_auto_gain_token(gain):
            gain = gain.upper()
        else:
            gain = number(config, 'gain', 0, 100)
        try:
            sample_rate = number(config, 'sample_rate', 0, 100e6, positive=True)
        except ValueError:
            value = config.get('sample_rate')
            shown = f' ({value/1e6:g} MHz)' if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else ''
            raise ValueError(f'Target {entry_index+1}: sample rate{shown} must be greater than 0 and at most 100 MHz. '
                             'In the designer enter 6 for 6 MHz. Edit the saved target using its pencil icon, then Update target.') from None
        fb = filterbank_settings(config.get('filter_bank'))
        filter_bank = fb.to_dict() if fb else None
        config = {'_type': 'TargetConfig', 'feed_type': enum('Feed', config['feed_type']), 'gain': gain,
                  'filter_bank': filter_bank,
                  'center_freq': number(config, 'center_freq', 0, 100e9, positive=True),
                  'sample_rate': sample_rate,
                  'bandwidth': number(config, 'bandwidth', 0, 100e9, positive=True),
                  'integration_time': number(config, 'integration_time', 0, 86400, positive=True),
                  'spectral_resolution': number(config, 'spectral_resolution', 16, 1048576, integer=True)}
        if config['center_freq'] <= config['bandwidth'] / 2:
            raise ValueError('Bandwidth must leave the entire frequency range above zero Hz')
        direction = entry.get('direction', 'ALL')
        if mode == 'FIVE_POINT_SCAN' and direction not in ('ALL','C','N','S','E','W'):
            raise ValueError('Choose a valid five-point direction')
        directions = (('C', 'N', 'S', 'E', 'W') if direction == 'ALL' else (direction,)) if mode == 'FIVE_POINT_SCAN' else (None,)
        if mode == 'OFFSET_SCAN':
            target['scan'] = {'_type': 'OffsetScan', 'offset': number(entry, 'offset', -180, 180),
                              'rate': number(entry, 'rate', -10, 10), 'angle': number(entry, 'angle', 0, 360)}
            if 'lead_seconds' in entry:
                lead = entry['lead_seconds']
                if type(lead) not in (int, float) or not math.isfinite(lead) or lead <= 0:
                    raise ValueError(f'Target {entry_index+1}: enter a lead time greater than zero seconds')
                target['scan']['lead_seconds'] = float(lead)
        for direction in directions:
            if len(targets) >= MAX_TARGETS:
                raise ValueError(f'Observation exceeds {MAX_TARGETS} scan positions')
            point, setup = deepcopy(target), deepcopy(config)
            if direction:
                point['scan'] = {'_type': 'FivePointScan', 'offset': number(entry, 'offset', 0, 90, positive=direction != 'C'), 'direction': direction}
            point.update(obs_id=obs_id, tgt_idx=len(targets))
            setup.update(obs_id=obs_id, tgt_idx=len(targets))
            targets.append(point)
            configs.append(setup)
    # Include frequency coverage and per-integration rounding in the time budget.
    durations = []
    scan_count = 0
    for config in configs:
        windows = config['bandwidth'] / (config['sample_rate'] * USABLE_BANDWIDTH)
        if not math.isfinite(windows) or windows > 10000:
            raise ValueError('Observation exceeds 10,000 integrations; reduce bandwidth or increase sample rate')
        scan_count += max(1, math.ceil(windows)) * math.ceil(config['integration_time'] / MAX_SCAN_DURATION_SEC)
        if scan_count > 10000:
            raise ValueError('Observation exceeds 10,000 integrations; reduce bandwidth or duration, or increase sample rate')
        parsed = TargetConfig.from_dict(config)
        scans = TargetScanSet(tgt_idx=parsed.tgt_idx)
        scans.determine_scans(obs_id, parsed)
        if parsed.filter_bank is not None and parsed.filter_bank.enabled:
            for center in {scan.center_freq for scan in scans.scans}:
                validate_filterbank_capture(parsed.filter_bank,center,parsed.sample_rate,parsed.spectral_resolution)
        durations.append(scans.freq_scans * scans.scan_iterations * scans.scan_duration)
    with _ALTITUDE_LOCK, iers.conf.set_temp('auto_download', False), iers.conf.set_temp('auto_max_age', None):
        estimate = estimate_duration(dish, targets, configs, durations, now)
    budget = estimate['total']
    stamp = lambda dt: {'_type': 'datetime', 'value': dt.isoformat()}
    obs = {'_type': 'ObsModel', 'obs_id': obs_id, 'title': title.strip(), 'description': description,
           'dsh_id': dish['dsh_id'], 'targets': targets, 'target_configs': configs,
           'created': stamp(now), 'scheduling_block_start': stamp(now),
           'scheduling_block_end': stamp(now + timedelta(seconds=budget)),
           'total_integration_time': estimate['integration'], 'estimated_slewing_time': estimate['slew'],
           'estimated_observation_duration': fmt_duration(budget)}
    for field in ('diameter', 'latitude', 'longitude', 'height'):
        obs[field] = dish.get(field, 0)
    obs['f/d_ratio'] = dish.get('fd_ratio', 0)
    settings = design.get('settings') or {}
    if not isinstance(settings,dict) or set(settings) - set(OBS_SETTINGS):
        raise ValueError('Invalid imported observation settings')
    obs.update(deepcopy(settings))
    return ObsList.from_data(obs, now=now).to_dict(), estimate


def register_observation_design(app, web_url, web_token):
    def configured_dishes():
        if not web_token:
            raise RuntimeError('WEB authentication is not configured')
        upstream = requests.request('GET', web_url + '/api/dishes',
            headers={'X-Webhook-Token': web_token}, timeout=(3, 10), allow_redirects=False)
        body = upstream.json()
        if upstream.status_code != 200 or not isinstance(body, dict) or body.get('status') != 'success':
            raise RuntimeError('Could not load saved dish configuration from WEB')
        payload = body['payload']
        if not isinstance(payload, dict) or not isinstance(payload.get('dishes'), list):
            raise ValueError('Invalid saved dish configuration')
        return payload

    def snapshot(refresh=False):
        if not web_token:
            raise RuntimeError('WEB authentication is not configured')
        upstream = requests.request('GET', web_url + '/api/telescope/model',
            headers={'X-Webhook-Token': web_token}, timeout=(3, 30) if refresh else (3, 10), allow_redirects=False,
            **({'params': {'refresh': '1'}} if refresh else {}))
        body = upstream.json()
        if upstream.status_code != 200 or not isinstance(body, dict) or body.get('status') != 'success':
            raise RuntimeError('Could not load the telescope model')
        payload = body['payload']
        if not isinstance(payload, dict):
            raise ValueError('Invalid telescope snapshot')
        if payload.get('tm_connected') is False or payload.get('stale'):
            raise RuntimeError('TM is unavailable or its snapshot is stale')
        model = payload['telescope_model']
        if not isinstance(model, dict):
            raise ValueError('Invalid telescope model')
        return model

    def dishes_from(model):
        return (((model.get('dsh_mgr') or {}).get('dish_store') or {}).get('dish_list') or [])

    @app.post('/api/design/import')
    def design_import():
        try:
            body = request.get_json()
            if set(body) != {'definition'}:
                raise ValueError('Supply an observation definition JSON object or list')
            return jsonify(status='success',payload={'observations':import_definition(body['definition'])})
        except (ValueError,TypeError,KeyError,AttributeError,SchemaError,XAPIValidationFailed) as error:
            return jsonify(status='error',code='invalid_definition',message=f'Could not open observation definition: {error}'),400

    @app.get('/api/design/options')
    def design_options():
        try:
            configuration = configured_dishes()
            # Connection status controls injection only. Saved definitions and
            # planning tools remain available without a live telescope model.
            try:
                snapshot(refresh=request.args.get('refresh') == '1')
                tm_connected = True
            except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError):
                tm_connected = False
            response = jsonify(status='success', payload={'dishes': configuration['dishes'],
                'profile': configuration.get('profile'), 'tm_connected': tm_connected,
                'catalogue': json.loads(CATALOGUE.read_text()), 'feeds': FEEDS, 'bodies': BODIES})
            response.headers['Cache-Control'] = 'no-store'
            return response
        except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError):
            return jsonify(status='error', message='Could not load designer options from WEB. Check its connection and refresh.'), 503

    @app.post('/api/design/<operation>')
    def design_observation(operation):
        if operation not in ('preview', 'submit'):
            return jsonify(status='error', message='Unknown designer operation'), 404
        try:
            if operation == 'preview':
                dishes = configured_dishes()['dishes']
            else:
                model = snapshot()
                selected = request.get_json().get('dsh_id')
                # Injection checks the actual live configuration, including a
                # fresh snapshot before rejecting a cached dish assignment.
                if selected and not any(d.get('dsh_id') == selected and d.get('dig_id') for d in dishes_from(model)):
                    model = snapshot(refresh=True)
                dishes = dishes_from(model)
        except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError):
            message = ('Saved dish configuration unavailable; could not preview the observation.' if operation == 'preview'
                       else 'TM unavailable; observation was not sent. You can continue designing and download its JSON.')
            return jsonify(status='error', code='configuration_unavailable' if operation == 'preview' else 'not_connected', message=message), 503
        try:
            observation, estimate = plan_observation(request.get_json(), dishes)
        except (ValueError, TypeError, KeyError, SchemaError, XAPIValidationFailed) as error:
            return jsonify(status='error', code='invalid_request', message=str(error)), 400
        if operation == 'preview':
            return jsonify(status='success', payload=observation, estimate=estimate)
        obs_id = observation['obs_list'][0]['obs_id']
        try:
            upstream = requests.request('POST', web_url + '/webhook', headers={'X-Webhook-Token': web_token},
                json={'event': 'alston-rt.ui.odt', 'timestamp': datetime.now(timezone.utc).isoformat(), 'message': observation},
                timeout=(3, 30), allow_redirects=False)
            body = upstream.json()
            if not isinstance(body, dict) or body.get('status') not in ('success', 'error') or not isinstance(body.get('message'), str):
                raise ValueError('Invalid WEB response')
            body['obs_id'] = obs_id
            return jsonify(body), upstream.status_code
        except (requests.RequestException, ValueError):
            return jsonify(status='error', code='outcome_unknown', obs_id=obs_id,
                message='Submission was not confirmed. Check the schedule for this observation ID before submitting again.'), 502

    @app.get('/api/design/altitude')
    def design_altitude():
        try:
            dishes = configured_dishes()['dishes']
        except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError):
            return jsonify(status='error', message='Saved dish configuration unavailable; could not load dish location.'), 503
        try:
            dish = next((d for d in dishes
                         if d['dsh_id'] == request.args.get('dsh_id')), None)
            if dish is None:
                raise ValueError('Select a configured dish to plot target altitude')
            target = {key: request.args.get(key) for key in ('source', 'catalogue_id', 'body')}
            if target['source'] in ('icrs', 'galactic', 'altaz'):
                target.update(lon=float(request.args.get('lon', '')), lat=float(request.args.get('lat', '')))
            return jsonify(status='success', payload=altitude_forecast(target, dish))
        except (ValueError, TypeError, KeyError) as error:
            return jsonify(status='error', code='invalid_request', message=str(error)), 400
