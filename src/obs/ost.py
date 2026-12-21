"""Durable observation bookings, independent of TM, OET and config profiles."""
from calendar import monthrange
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

UTC = timezone.utc


class OSTError(ValueError):
    def __init__(self, message, code='invalid_request', status=400):
        super().__init__(message)
        self.code, self.status = code, status


def utc(value):
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if result.tzinfo is None:
            raise ValueError()
        return result.astimezone(UTC)
    except (ValueError, TypeError, AttributeError, OverflowError) as error:
        raise OSTError('Use ISO 8601 timestamps with an explicit timezone') from error


def horizon(now):
    month = now.year * 12 + now.month - 1 + 6
    year, month = divmod(month, 12)
    return now.replace(year=year, month=month + 1,
                       day=min(now.day, monthrange(year, month + 1)[1]))


class OSTStore:
    def __init__(self, path=None, environment='observatory-live', clock=None):
        if not isinstance(environment, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', environment):
            raise OSTError('Invalid OST environment')
        self.path = Path(path or Path.home() / '.local/share/dmd2000/ost/ost.sqlite').expanduser().resolve()
        self.environment = environment
        self.clock = clock or (lambda: datetime.now(UTC))

    @contextmanager
    def connection(self, write=False):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Create private database files even on hosts with a permissive umask.
        descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(descriptor)
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS ost_reservations (
                    id TEXT PRIMARY KEY, environment TEXT NOT NULL,
                    type TEXT NOT NULL CHECK(type IN ('BOOKING','MAINTENANCE')),
                    dsh_id TEXT NOT NULL, digitiser_id TEXT,
                    title TEXT NOT NULL, owner TEXT NOT NULL,
                    start TEXT NOT NULL, end TEXT NOT NULL CHECK(end > start),
                    status TEXT NOT NULL CHECK(status IN ('BOOKED','CANCELLED')),
                    source_json TEXT, definition_json TEXT, source_filename TEXT,
                    revision INTEGER NOT NULL DEFAULT 1,
                    created TEXT NOT NULL, updated TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ost_calendar
                    ON ost_reservations(environment,status,start,end);
                CREATE TABLE IF NOT EXISTS ost_history (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    reservation_id TEXT NOT NULL REFERENCES ost_reservations(id),
                    actor TEXT NOT NULL, action TEXT NOT NULL, timestamp TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL
                );
            ''')
            if db.execute('PRAGMA user_version').fetchone()[0] < 2:
                db.execute('BEGIN IMMEDIATE')
                if not any(col['name'] == 'source_filename' for col in db.execute('PRAGMA table_info(ost_reservations)')):
                    db.execute('ALTER TABLE ost_reservations ADD COLUMN source_filename TEXT')
                db.execute('PRAGMA user_version=2')
                db.commit()
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def settings(self):
        now = self.clock()
        first = now.replace(minute=0, second=0, microsecond=0)
        if first < now:
            first += timedelta(hours=1)
        return dict(environment=self.environment, timezone='UTC', block_minutes=60,
                    now=now.isoformat(), bookable_start=first.isoformat(),
                    horizon_end=horizon(now).isoformat(), execution_enabled=True)

    @staticmethod
    def view(row, detail=False, now=None):
        result = dict(row)
        source = result.pop('source_json')
        definition = result.pop('definition_json')
        result['has_observation'] = definition is not None
        observation = json.loads(definition) if definition else None
        result['observation_id'] = observation.get('obs_id') if observation else None
        result['window_ended'] = utc(result['end']) <= (now or datetime.now(UTC))
        if detail:
            result['observation'] = observation
            result['source_observation'] = json.loads(source) if source else None
        else:
            result.pop('source_filename', None)
        return result

    def _get(self, db, identifier):
        row = db.execute('SELECT * FROM ost_reservations WHERE environment=? AND id=?',
                         (self.environment, identifier)).fetchone()
        if row is None:
            raise OSTError('Booking was not found in this environment', 'not_found', 404)
        return row

    def get(self, identifier):
        with self.connection() as db:
            result = self.view(self._get(db, identifier), True, self.clock())
            result['history'] = [dict(row) for row in db.execute(
                'SELECT actor,action,timestamp FROM ost_history WHERE reservation_id=? ORDER BY sequence',
                (identifier,))]
            return result

    def calendar(self, start, end, dishes, dsh_id=None):
        low, high = utc(start), utc(end)
        if high <= low or high - low > timedelta(days=42):
            raise OSTError('Request a calendar interval of up to 42 days')
        with self.connection() as db:
            rows = db.execute('''SELECT * FROM ost_reservations WHERE environment=?
                AND start < ? AND end > ? ORDER BY start,id''',
                (self.environment, high.isoformat(), low.isoformat())).fetchall()
        reservations = [self.view(row, now=self.clock()) for row in rows]
        settings = self.settings()
        first, last = utc(settings['bookable_start']), utc(settings['horizon_end'])
        slots = []
        cursor = low.replace(minute=0, second=0, microsecond=0)
        if cursor < low:
            cursor += timedelta(hours=1)
        selected = [dish for dish in dishes if dsh_id is None or dish['dsh_id'] == dsh_id]
        if dsh_id is not None and not selected:
            raise OSTError('Choose a dish in the current configuration profile')
        while cursor + timedelta(hours=1) <= high:
            finish = cursor + timedelta(hours=1)
            for dish in selected:
                conflicts = [r for r in reservations if r['status'] == 'BOOKED'
                             and utc(r['start']) < finish and utc(r['end']) > cursor
                             and (r['dsh_id'] == dish['dsh_id'] or
                                  (dish.get('dig_id') and r['digitiser_id'] == dish['dig_id']))]
                slots.append(dict(dsh_id=dish['dsh_id'], start=cursor.isoformat(), end=finish.isoformat(),
                                  available=cursor >= first and finish <= last and not conflicts,
                                  reservation_ids=[r['id'] for r in conflicts],
                                  shared_reservations=[dict(dig_id=r['digitiser_id'], dsh_id=r['dsh_id'])
                                                       for r in conflicts if r['dsh_id'] != dish['dsh_id']]))
            cursor = finish
        return dict(**settings, reservations=[r for r in reservations if dsh_id is None or r['dsh_id'] == dsh_id],
                    slots=slots)

    @staticmethod
    def plan(source, dish, start, end):
        if end <= start:
            raise OSTError('Choose an end time after the start')
        # Reuse the designer's bounded validation and duration calculation.
        # Import lazily: pure calendar operations need no astronomy calculations.
        from ui.obs_design import import_definition, plan_observation
        try:
            json.dumps(source, allow_nan=False)
            designs = import_definition(deepcopy(source), now=start)
            if len(designs) != 1:
                raise ValueError('Assign exactly one observation per booking')
            design = designs[0]
            if design['dsh_id'] not in (None, '', dish['dsh_id']):
                raise ValueError('The observation dish must match the booked dish')
            design['dsh_id'] = dish['dsh_id']
            if not design['title']:
                design['title'] = 'Scheduled observation'
            observations, estimate = plan_observation(design, [dish], now=start)
            estimate['margin'] = int((end-start).total_seconds()) - estimate['total']
            return observations['obs_list'][0], estimate
        except Exception as error:
            raise OSTError('Invalid observation definition: ' + str(error)) from error

    @staticmethod
    def _observation_id(db, identifier, old, start, dish_id):
        """Choose an archive ID inside the booking write transaction."""
        prefix = f'OST-{start:%Y-%m-%dT%H%M%SZ}-{dish_id}-'
        if old and old['definition_json']:
            previous = json.loads(old['definition_json'])['obs_id']
            # Preserve legacy references and the suffix chosen on a prior save.
            if previous == 'OST-' + identifier or (utc(old['start']) == start and old['dsh_id'] == dish_id):
                return previous
        # Admission receipts are keyed globally. Include cancelled reservations
        # and other environments when checking the shortened UUID for collisions.
        used = {row[0] for row in db.execute('''SELECT json_extract(definition_json, '$.obs_id')
            FROM ost_reservations WHERE start=? AND dsh_id=? AND id!=? AND definition_json IS NOT NULL''',
            (start.isoformat(), dish_id, identifier))}
        for offset in range(0, 32, 8):
            candidate = prefix + identifier[offset:offset+8]
            if candidate not in used:
                return candidate
        raise OSTError('Could not allocate a unique observation ID for this dish and time',
                       'observation_id_conflict', 409)

    def _snapshot(self, source, dish, start, end, obs_id):
        if source is None:
            return None
        from sdk.util.format import fmt_duration
        snapshot, estimate = self.plan(source, dish, start, end)
        if estimate['margin'] < 0:
            raise OSTError(f"Observation exceeds the booking by {fmt_duration(-estimate['margin'])} "
                           f"(estimated {fmt_duration(estimate['total'])}, booked {fmt_duration((end-start).total_seconds())})")
        snapshot['obs_id'] = obs_id
        for item in snapshot['targets'] + snapshot['target_configs']:
            item['obs_id'] = snapshot['obs_id']
        snapshot['scheduling_block_start'] = {'_type': 'datetime', 'value': start.isoformat()}
        snapshot['scheduling_block_end'] = {'_type': 'datetime', 'value': end.isoformat()}
        return json.dumps(snapshot, allow_nan=False)

    def save(self, changes, dishes, actor, identifier=None):
        allowed = {'type', 'dsh_id', 'title', 'start', 'end', 'observation', 'source_filename', 'revision'}
        if not isinstance(changes, dict) or not changes or set(changes) - allowed:
            raise OSTError('Supply booking fields: type, dsh_id, title, start, end, observation, source_filename and revision')
        if 'source_filename' in changes:
            filename = changes['source_filename']
            if (changes.get('observation') is None or not isinstance(filename, str)
                    or not filename.strip() or len(filename) > 255 or filename in ('.', '..')
                    or '/' in filename or '\\' in filename or not filename.isprintable()):
                raise OSTError('Supply a filename without a path alongside the observation definition')
        if not isinstance(actor, str) or not actor.strip() or len(actor) > 128:
            raise OSTError('A valid booking actor is required')
        with self.connection(write=True) as db:
            old = self._get(db, identifier) if identifier else None
            if old:
                self._editable(old, changes.get('revision'))
            identifier = identifier or uuid4().hex
            value = dict(old) if old else dict(type='BOOKING')
            value.update({key: val for key, val in changes.items() if key not in ('revision', 'observation')})
            if not all(key in value for key in ('dsh_id', 'start', 'end', 'title')):
                raise OSTError('Supply a dish, title, start and end')
            if value['type'] not in ('BOOKING', 'MAINTENANCE'):
                raise OSTError('Choose BOOKING or MAINTENANCE')
            if not isinstance(value['title'], str) or not 1 <= len(value['title'].strip()) <= 255:
                raise OSTError('Enter a title of 1–255 characters')
            start, end = utc(value['start']), utc(value['end'])
            now = self.clock()
            if any(t.minute or t.second or t.microsecond for t in (start, end)) or end <= start:
                raise OSTError('Reserve consecutive whole hours on UTC hour boundaries')
            if start < now or end > horizon(now):
                raise OSTError('Book future time within the next six calendar months')
            dish = next((d for d in dishes if d['dsh_id'] == value['dsh_id']), None)
            if dish is None:
                raise OSTError('Choose a dish in the current configuration profile')
            source = changes.get('observation', json.loads(old['source_json']) if old and old['source_json'] else None)
            filename = changes.get('source_filename') if 'observation' in changes else value.get('source_filename')
            if value['type'] == 'MAINTENANCE' and source is not None:
                raise OSTError('Maintenance cannot have an observation definition')
            obs_id = self._observation_id(db, identifier, old, start, dish['dsh_id']) if source is not None else None
            snapshot = self._snapshot(source, dish, start, end, obs_id)
            if snapshot is not None:
                definition = json.loads(snapshot)
                definition.update(booking_id=identifier, booking_title=value['title'].strip())
                snapshot = json.dumps(definition, allow_nan=False)
            digitiser = dish.get('dig_id') or None
            conflict = db.execute('''SELECT id,dsh_id,title,start,end FROM ost_reservations WHERE environment=?
                AND status='BOOKED' AND id != ? AND start < ? AND end > ?
                AND (dsh_id=? OR (digitiser_id IS NOT NULL AND digitiser_id=?)) LIMIT 1''',
                (self.environment, identifier, end.isoformat(), start.isoformat(), value['dsh_id'], digitiser)).fetchone()
            if conflict:
                resource = ('Dish ' + value['dsh_id'] if conflict['dsh_id'] == value['dsh_id'] else
                            'Shared digitiser ' + digitiser + ' (booked by ' + conflict['dsh_id'] + ')')
                start_label = utc(conflict['start']).strftime('%Y-%m-%d %H:%M')
                end_label = utc(conflict['end']).strftime('%Y-%m-%d %H:%M')
                raise OSTError(f'{resource} is already reserved for "{conflict["title"]}" '
                               f'from {start_label} to {end_label} UTC', 'booking_conflict', 409)
            stamp = now.isoformat()
            record = dict(id=identifier, environment=self.environment, type=value['type'],
                          dsh_id=value['dsh_id'], digitiser_id=digitiser, title=value['title'].strip(),
                          owner=old['owner'] if old else actor, start=start.isoformat(), end=end.isoformat(),
                          status='BOOKED', source_json=json.dumps(source, allow_nan=False) if source is not None else None,
                          definition_json=snapshot, source_filename=filename, revision=old['revision'] + 1 if old else 1,
                          created=old['created'] if old else stamp, updated=stamp)
            if old:
                db.execute('UPDATE ost_reservations SET ' + ','.join(k + '=?' for k in record) + ' WHERE id=?',
                           (*record.values(), identifier))
            else:
                db.execute('INSERT INTO ost_reservations (' + ','.join(record) + ') VALUES ('
                           + ','.join('?' for _ in record) + ')', tuple(record.values()))
            self._audit(db, record, actor, 'UPDATED' if old else 'CREATED')
            return self.view(record, True, now)

    def _editable(self, row, revision):
        if type(revision) is not int:
            raise OSTError('Supply the current integer revision', 'revision_required', 428)
        if row['revision'] != revision:
            raise OSTError('Booking changed; refresh before saving', 'version_conflict', 409)
        if row['status'] != 'BOOKED' or utc(row['start']) <= self.clock():
            raise OSTError('Only future, uncancelled reservations can be changed', 'booking_closed', 409)

    def _audit(self, db, record, actor, action):
        db.execute('INSERT INTO ost_history(reservation_id,actor,action,timestamp,snapshot_json) VALUES (?,?,?,?,?)',
                   (record['id'], actor, action, record['updated'], json.dumps(record)))

    def cancel(self, identifier, revision, actor):
        with self.connection(write=True) as db:
            record = dict(self._get(db, identifier))
            self._editable(record, revision)
            record.update(status='CANCELLED', revision=record['revision'] + 1, updated=self.clock().isoformat())
            db.execute('UPDATE ost_reservations SET status=?,revision=?,updated=? WHERE id=?',
                       (record['status'], record['revision'], record['updated'], identifier))
            self._audit(db, record, actor, 'CANCELLED')
            return self.view(record, True, self.clock())
