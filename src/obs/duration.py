"""Offline observation timing from the selected mount and time-dependent pointings."""
from collections import defaultdict
import math

import numpy as np
from astropy import units as u
from astropy.coordinates import AltAz, EarthLocation, SkyCoord, get_body
from astropy.time import Time

from dsh.drivers.md01.md01_config import MD01Config
from sdk.models.target import OffsetScan

# Survey planning allowances, independent of integration and mechanical travel.
STARTUP = 10
FEED_CHANGE = 10
SETTLE = 5
DIRECTIONS = {'C': 0, 'N': 0, 'S': 180, 'E': 90, 'W': 270}


def _positions(targets, feeds, durations, times, location):
    """Batch both ends of each integration by coordinate frame or solar system body."""
    groups = defaultdict(list)
    positions = np.empty((len(targets), 2, 2))
    offsets = np.zeros((len(targets), 2))
    angles = np.zeros(len(targets))
    for i, target in enumerate(targets):
        if target.get('altaz'):
            positions[i] = target['altaz']['alt'], target['altaz']['az']
            continue
        sky = target.get('sky_coord')
        groups[sky['frame'] if sky else target['id']].append(i)
        scan = target.get('scan')
        if not scan:
            continue
        if scan['_type'] == 'FivePointScan':
            angles[i] = DIRECTIONS[scan['direction']]
            if scan['direction'] != 'C':
                offsets[i] = scan['offset']
        else:
            angles[i] = scan['angle']
            offsets[i] = scan['offset']
            if feeds[i] != 'LOAD':
                offsets[i, 1] += scan['rate'] * durations[i]

    for source, indices in groups.items():
        epochs = times[indices]
        frame = AltAz(obstime=epochs, location=location)
        if source in ('icrs', 'galactic'):
            lon, lat = ('ra', 'dec') if source == 'icrs' else ('l', 'b')
            coords = [targets[i]['sky_coord'] for i in indices]
            sky = SkyCoord([[c[lon]] for c in coords], [[c[lat]] for c in coords],
                           unit='deg', frame=source)
        else:
            sky = get_body(source.lower(), epochs, location=location, ephemeris='builtin')
        pointing = sky.transform_to(frame)
        if offsets[indices].any():
            pointing = pointing.directional_offset_by(angles[indices, None]*u.deg, offsets[indices]*u.deg)
        positions[indices, :, 0] = pointing.alt.deg
        positions[indices, :, 1] = pointing.az.deg
    return positions


def _encoder(position, previous, config):
    """Match MD01 short_way selection, including literal (non-wrapping) azimuth."""
    alt, az = position
    choices = [(alt, az)]
    if config['short_way']:
        choices.append((180-alt, (az+180) % 360))
    reachable = [(a, z) for a, z in choices
                 if config['min_alt'] <= a + config['offset_alt'] <= config['max_alt']
                 and config['min_az'] <= z + config['offset_az'] <= config['max_az']]
    if not reachable:
        return (alt, az), False
    return min(reachable, key=lambda p: abs(p[1]-previous[1])), True


def estimate_duration(dish, targets, configs, durations, start):
    """Return seconds on the critical path. LOAD may run while the mount moves."""
    driver = dish.get('driver_type')
    if isinstance(driver, dict):
        driver = driver.get('value')
    fixed = driver == 'DRIFT'
    config = {**MD01Config().to_dict(), **(dish.get('driver_config') or {})}
    speed = 0 if fixed else config['rotation_speed']
    if not fixed and (type(speed) not in (float, int) or not math.isfinite(speed) or speed <= 0):
        raise ValueError('Configure a positive dish rotation speed in degrees per second')
    feeds = [c['feed_type']['value'] for c in configs]
    overhead = np.zeros(len(targets))
    overhead[0] = STARTUP
    for i, target in enumerate(targets):
        if i and feeds[i] != feeds[i-1]:
            overhead[i] += FEED_CHANGE
        scan = target.get('scan')
        if scan and scan['_type'] == 'OffsetScan' and feeds[i] != 'LOAD':
            overhead[i] += OffsetScan(**scan).lead_seconds

    durations = np.asarray(durations, dtype=float)
    integration = int(sum(durations))
    slew = np.zeros(len(targets))
    settling = np.zeros(len(targets))
    warnings = []
    if not fixed:
        location = EarthLocation.from_geodetic(dish.get('longitude', 0), dish.get('latitude', 0),
                                               dish.get('height', 0))
        # Refine the timeline in batches. A change in travel time moves all
        # subsequent sky positions. Bound iterations near encoder discontinuities.
        for attempt in range(6):
            finish = np.cumsum(overhead + slew + settling + durations)
            epochs = Time(start) + np.column_stack((finish-durations, finish))*u.s
            positions = _positions(targets, feeds, durations, epochs, location)
            previous = config['stow_alt'], config['stow_az']
            travel = np.zeros_like(slew)
            settle = np.zeros_like(settling)
            unreachable = []
            for i, (first, last) in enumerate(positions):
                dest, valid = _encoder(first, previous, config)
                distance = max(abs(dest[0]-previous[0]), abs(dest[1]-previous[1]))
                previous, end_valid = _encoder(last, dest, config)
                if not valid or not end_valid:
                    unreachable.append(i+1)
                if distance <= config['resolution']:
                    continue
                seconds = math.ceil(distance / speed)
                overlap = durations[i] if feeds[i] == 'LOAD' else 0
                travel[i] = max(0, seconds-overlap)
                settle[i] = max(0, SETTLE-max(0, overlap-seconds))
            if np.array_equal(travel+settle, slew+settling):
                slew, settling = travel, settle
                break
            if attempt == 5:
                # Use the longer of the last two estimates for each move.
                longer = travel+settle > slew+settling
                travel[~longer], settle[~longer] = slew[~longer], settling[~longer]
                warnings.append('Slew estimates varied with arrival time. Allow extra time.')
            slew, settling = travel, settle
        if unreachable:
            warnings.append(f'{len(unreachable)} target(s) outside mount limits at start or end, '
                            f'beginning with target {unreachable[0]}. Check the observing time.')
    mechanical = int(slew.sum())
    other = math.ceil(overhead.sum() + settling.sum())
    return dict(integration=integration, slew=mechanical, overhead=other,
                total=integration+mechanical+other, rotation_speed=speed, warnings=warnings)
