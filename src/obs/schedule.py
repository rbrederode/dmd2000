"""TM's pull-based schedule reconciliation and durable admission coordination.

Reservations live in SQLite; execution state and outcomes live in obs metadata.
Claims are permanent admission receipts, never copies of execution outcomes.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
from uuid import uuid4

from obs.ost import OSTStore, utc
from sdk.ipc.action import Action
from sdk.models.comms import CommunicationStatus
from sdk.models.dsh import Capability, DishMode
from sdk.models.health import HealthState
from sdk.models.obs import ObsModel, ObsState, ObsTransition, ACTIVE_OBSERVATION_STATES

logger = logging.getLogger(__name__)
UTC = timezone.utc
POLL_TIMER = 'ost_reconcile_timer'
DEADLINE_PREFIX = 'ost_deadline:'


class AdmissionError(ValueError):
    pass


class ScheduleRepository:
    """Open an existing local OST database; never manufacture an empty schedule."""
    def __init__(self, path=None, environment='observatory-live'):
        settings = OSTStore(path, environment)
        self.path, self.environment = settings.path, settings.environment

    @contextmanager
    def transaction(self, write=False):
        db = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=1,
                             isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            # Check the reservation schema before adding our coordination table.
            db.execute('SELECT id,environment,type,dsh_id,digitiser_id,start,end,status,revision,definition_json '
                       'FROM ost_reservations LIMIT 0')
            db.execute('''CREATE TABLE IF NOT EXISTS ost_claims (
                obs_id TEXT PRIMARY KEY, environment TEXT NOT NULL,
                booking_id TEXT, revision INTEGER, owner TEXT NOT NULL,
                claimed_at TEXT NOT NULL, dsh_id TEXT NOT NULL,
                dig_id TEXT NOT NULL, deadline TEXT NOT NULL, released_at TEXT,
                UNIQUE(environment,booking_id))''')
            # Upgrade old databases once. Recheck under the write lock in case
            # another TM opened the same database at the same time.
            def needs_upgrade():
                return not any(row['name'] == 'released_at' for row in db.execute('PRAGMA table_info(ost_claims)'))
            if needs_upgrade():
                db.execute('BEGIN IMMEDIATE')
                if needs_upgrade():
                    db.execute('ALTER TABLE ost_claims ADD COLUMN released_at TEXT')
                db.commit()
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def read(self, now):
        with self.transaction() as db:
            claims = {r['obs_id']: dict(r) for r in db.execute(
                'SELECT * FROM ost_claims WHERE environment=?', (self.environment,))}
            # Unclaimed expired bookings are included for missed-observation metadata.
            rows = db.execute('''SELECT r.* FROM ost_reservations r
                LEFT JOIN ost_claims c ON c.environment=r.environment AND c.booking_id=r.id
                WHERE r.environment=? AND r.type='BOOKING' AND r.status='BOOKED'
                AND r.definition_json IS NOT NULL AND r.start < ?
                AND (r.end > ? OR c.obs_id IS NULL) ORDER BY r.start,r.id''',
                (self.environment, (now + timedelta(hours=48)).isoformat(), now.isoformat()))
            return [dict(r) for r in rows], claims

    def release(self, obs_id, owner, now):
        """End the resource hold without losing the permanent replay guard."""
        with self.transaction(write=True) as db:
            db.execute('''UPDATE ost_claims SET released_at=?
                WHERE environment=? AND obs_id=? AND owner=? AND released_at IS NULL''',
                (now.isoformat(), self.environment, obs_id, owner))

    def _check_resources(self, db, owner, now, dsh_id, dig_id):
        other = db.execute('''SELECT obs_id,dsh_id,dig_id,deadline FROM ost_claims
            WHERE environment=? AND owner != ? AND released_at IS NULL
            AND deadline>? AND (dsh_id=? OR dig_id=?) ORDER BY deadline LIMIT 1''',
            (self.environment, owner, now.isoformat(), dsh_id, dig_id)).fetchone()
        if other:
            raise AdmissionError(
                f"Resources have an unresolved claim from another TM instance: {other['obs_id']} "
                f"holds dish {other['dsh_id']} and digitiser {other['dig_id']} until {other['deadline']}")

    def claim(self, obs, booking, dig_id, owner, now, guard, missed=False):
        """Recheck revision, reservations and admission identity in one transaction."""
        with self.transaction(write=True) as db:
            if db.execute('SELECT 1 FROM ost_claims WHERE obs_id=?', (obs.obs_id,)).fetchone():
                raise AdmissionError('This observation already has an admission claim')
            if booking:
                row = db.execute('SELECT * FROM ost_reservations WHERE environment=? AND id=?',
                                 (self.environment, booking['id'])).fetchone()
                if (row is None or row['status'] != 'BOOKED' or row['type'] != 'BOOKING'
                        or row['revision'] != booking['revision'] or not row['definition_json']):
                    raise AdmissionError('Booking changed or was cancelled; schedule refresh required')
                definition = json.loads(row['definition_json'])
                if definition.get('obs_id') != obs.obs_id or row['dsh_id'] != obs.dsh_id:
                    raise AdmissionError('Booking observation identity does not match')
                if not missed and row['digitiser_id'] != dig_id:
                    raise AdmissionError('Live digitiser assignment differs from the booked resource')
                start, end = utc(row['start']), utc(row['end'])
            else:
                start, end = obs.scheduling_block_start, obs.scheduling_block_end
            if end is None or start is None:
                raise AdmissionError('Database-coordinated observations require a bounded scheduling window')
            if missed:
                if end > now:
                    raise AdmissionError('Booking has not expired')
                deadline = end
            else:
                if start > now or end <= now:
                    raise AdmissionError('Observation is outside its scheduling window')
                rows = db.execute('''SELECT * FROM ost_reservations WHERE environment=?
                    AND status='BOOKED' AND end>? AND start<?
                    AND (dsh_id=? OR digitiser_id=?) ORDER BY start''',
                    (self.environment, now.isoformat(), end.isoformat(), obs.dsh_id, dig_id))
                deadline = end
                for row in rows:
                    if booking and row['id'] == booking['id']:
                        continue
                    if utc(row['start']) <= now:
                        raise AdmissionError(f'Resources reserved by booking {row["id"]} ({row["dsh_id"]})')
                    deadline = min(deadline, utc(row['start']))
                deadline -= timedelta(seconds=guard)
                if deadline <= now:
                    raise AdmissionError('No usable time remains before resource handover')
                self._check_resources(db, owner, now, obs.dsh_id, dig_id)
            db.execute('''INSERT INTO ost_claims
                (obs_id,environment,booking_id,revision,owner,claimed_at,dsh_id,dig_id,deadline)
                VALUES (?,?,?,?,?,?,?,?,?)''',
                (obs.obs_id, self.environment, booking['id'] if booking else None,
                 booking['revision'] if booking else None, owner, now.isoformat(),
                 obs.dsh_id, dig_id, deadline.isoformat()))
            return deadline

    def tighten_deadline(self, obs, owner, now, guard, dig_id=None):
        """New reservations can shorten an admitted manual observation's window."""
        with self.transaction(write=True) as db:
            claim = db.execute('SELECT * FROM ost_claims WHERE environment=? AND obs_id=? AND owner=?',
                               (self.environment, obs.obs_id, owner)).fetchone()
            if claim is None:
                raise AdmissionError('Execution claim is missing')
            restarting = dig_id is not None
            if restarting:
                if claim['dig_id'] != dig_id or claim['dsh_id'] != obs.dsh_id:
                    raise AdmissionError('Live resource assignment changed after admission')
                self._check_resources(db, owner, now, obs.dsh_id, dig_id)
            elif claim['released_at'] is not None:
                raise AdmissionError('Execution claim has already been released')
            if claim['booking_id']:
                booking = db.execute('SELECT status,revision FROM ost_reservations WHERE environment=? AND id=?',
                                     (self.environment, claim['booking_id'])).fetchone()
                if booking is None or booking['status'] != 'BOOKED' or booking['revision'] != claim['revision']:
                    raise AdmissionError('The admitted booking was changed or cancelled')
            deadline = utc(claim['deadline'])
            rows = db.execute('''SELECT id,start FROM ost_reservations WHERE environment=?
                AND status='BOOKED' AND end>? AND start<? AND (dsh_id=? OR digitiser_id=?)''',
                (self.environment, now.isoformat(), obs.scheduling_block_end.isoformat(), obs.dsh_id, claim['dig_id']))
            for row in rows:
                if row['id'] != claim['booking_id']:
                    deadline = min(deadline, utc(row['start']) - timedelta(seconds=guard))
            if restarting and deadline <= now:
                raise AdmissionError('The admitted execution deadline has passed')
            db.execute('UPDATE ost_claims SET deadline=?, released_at=NULL WHERE obs_id=?',
                       (deadline.isoformat(), obs.obs_id))
            return deadline


class ScheduleSynchronizer:
    def __init__(self, tm, repository, guard_seconds=5, clock=None):
        self.tm, self.repository, self.guard = tm, repository, guard_seconds
        self.clock = clock or (lambda: datetime.now(UTC))
        # SQLite and TM are local. Keep a unique admission identity, but let a
        # second process distinguish a running controller from a dead one.
        self.owner = f'{os.getpid()}:{uuid4().hex}'
        self.lock = threading.RLock()
        self.managed = {}  # obs_id -> booking revision loaded into the pending queue
        self.admitted = {}  # obs_id -> deadline established by a successful DB claim
        self.recovering = set()
        self.recovery_owners = {}
        self.urgent_release = set()
        self.status = dict(enabled=True, environment=repository.environment, database=str(repository.path),
                           window_hours=48, interval_seconds=60, pending_count=0, last_success=None, last_error=None)
        tm.telmodel.schedule_sync = self.status

    @property
    def observations(self):
        return self.tm.telmodel.oda.obs_store

    def fail(self, error):
        self.status['last_error'] = str(error)
        logger.warning('OST schedule synchronization: %s', error)

    def metadata_path(self, obs_id):
        if not isinstance(obs_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:+-]{0,254}', obs_id):
            raise AdmissionError('Invalid observation ID for metadata storage')
        model = self.tm.telmodel
        if not (model.sdp.app.arguments or {}).get('scan_store_dir') and not model.scan_store_dir:
            raise AdmissionError('Observation archive directory is unknown; configure profile scan_store_dir or wait for SDP')
        return Path(self.tm.telmodel.get_scan_store_dir()).expanduser() / (obs_id.replace(':', '') + '-obs.json')

    def load_metadata(self, obs_id):
        path = self.metadata_path(obs_id)
        if not path.exists():
            return None
        obs = ObsModel.from_dict(json.loads(path.read_text()))
        if obs.obs_id != obs_id:
            raise AdmissionError('Metadata filename belongs to a different observation ID')
        return obs

    def save_metadata(self, obs):
        path = self.metadata_path(obs.obs_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.ost-', delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(obs.to_dict(), stream, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def complete(obs):
        return bool(obs.target_configs) and obs.tgt_idx >= len(obs.target_configs)

    @classmethod
    def terminal(cls, obs):
        return obs.obs_state in (ObsState.ABORTED, ObsState.FAULT) or cls.complete(obs)

    @staticmethod
    def _other_process_running(owner):
        # Older receipts have only a UUID. Preserve their metadata-based recovery.
        match = re.fullmatch(r'([1-9][0-9]*):[0-9a-f]{32}', owner)
        if not match or int(match[1]) == os.getpid():
            return False
        try:
            os.kill(int(match[1]), 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def _release_finished(self, claims, now):
        """Retry failed releases and reconcile old holds against the archive."""
        for obs_id, claim in claims.items():
            if claim['released_at'] or utc(claim['deadline']) <= now:
                continue
            if claim['owner'] == self.owner:
                current = self.observations.get_obs_by_id(obs_id)
                if current is not None and not self.terminal(current):
                    continue
            elif self._other_process_running(claim['owner']):
                continue
            try:
                saved = self.load_metadata(obs_id)
                if saved is None or not self.terminal(saved):
                    continue
                if saved.dsh_id != claim['dsh_id']:
                    raise AdmissionError('Archived dish does not match claim')
                self.repository.release(obs_id, claim['owner'], now)
                claim['released_at'] = now.isoformat()
                logger.info('Released resource claim for finished observation %s.', obs_id)
            except Exception as error:
                self.fail(f'Cannot reconcile claim {obs_id}: {error}')

    def ready(self, obs):
        model = self.tm.telmodel
        dish = model.dsh_mgr.get_dish_by_id(obs.dsh_id)
        dig = model.dig_store.get_dig_by_id(dish.dig_id) if dish else None
        return bool(dish and dig and model.dsh_mgr.tm_connected == CommunicationStatus.ESTABLISHED
                    and model.sdp.tm_connected == CommunicationStatus.ESTABLISHED
                    and dig.tm_connected == CommunicationStatus.ESTABLISHED
                    and dish.capability in (Capability.OPERATE_FULL, Capability.OPERATE_DEGRADED)
                    and dish.mode in (DishMode.STANDBY_LP, DishMode.STANDBY_FP, DishMode.OPERATE, DishMode.CONFIG)
                    and all(app.health in (HealthState.OK, HealthState.DEGRADED)
                            for app in (model.dsh_mgr.app, model.sdp.app, dig.app)))

    def eligible(self, obs):
        return obs.obs_id not in self.admitted and obs.obs_id not in self.recovering and self.ready(obs)

    def _remove(self, obs):
        self.tm.oet._deleted_observations[id(obs)] = obs
        self.observations.obs_list[:] = [entry for entry in self.observations.obs_list if entry is not obs]

    def reconcile(self, action=None):
        action = action if action is not None else Action()
        with self.lock:
            try:
                now = self.clock()
                rows, claims = self.repository.read(now)
                self.status['last_error'] = None
                self._release_finished(claims, now)
                incoming = {}
                for booking in rows:
                    try:
                        obs = ObsModel.from_dict(json.loads(booking['definition_json']))
                        self.metadata_path(obs.obs_id)  # Validate before touching the queue.
                        if obs.obs_id in incoming:
                            raise AdmissionError('Duplicate observation ID in schedule')
                        if obs.dsh_id != booking['dsh_id']:
                            raise AdmissionError('Scheduled definition has a different dish')
                        obs.scheduling_block_start, obs.scheduling_block_end = utc(booking['start']), utc(booking['end'])
                        obs.booking_id, obs.booking_title = booking['id'], booking['title']
                        incoming[obs.obs_id] = booking
                        existing = self.observations.get_obs_by_id(obs.obs_id)
                        if existing and (obs.obs_id in self.admitted or existing.obs_state != ObsState.EMPTY):
                            if existing.booking_id is None:
                                existing.booking_id, existing.booking_title = booking['id'], booking['title']
                            continue
                        if existing and obs.obs_id not in self.managed:
                            raise AdmissionError('Scheduled observation ID collides with manually submitted work')
                        claim = claims.get(obs.obs_id)
                        if claim and not claim['released_at'] and self._other_process_running(claim['owner']):
                            if existing:
                                self._remove(existing)
                            continue
                        saved = self.load_metadata(obs.obs_id)
                        if obs.obs_id in claims or saved is not None:
                            if existing:
                                self._remove(existing)
                            if saved is None:
                                raise AdmissionError('Claimed observation metadata is missing; automatic replay is disabled')
                            if saved.dsh_id != booking['dsh_id'] or (claim and saved.dsh_id != claim['dsh_id']):
                                raise AdmissionError('Archived dish does not match the scheduled claim')
                            obs = saved
                            obs.booking_id, obs.booking_title = booking['id'], booking['title']
                            if not self.terminal(obs):
                                # Defer hardware stop/release until connections are ready.
                                self.recovering.add(obs.obs_id)
                                if claim:
                                    self.recovery_owners[obs.obs_id] = claim['owner']
                            else:
                                self.recovering.discard(obs.obs_id)
                            self.observations.obs_list.append(obs)
                            self.managed[obs.obs_id] = booking
                            continue
                        if obs.scheduling_block_end <= now:
                            self.repository.claim(obs, booking, booking['digitiser_id'] or '', self.owner, now, self.guard, missed=True)
                            obs.obs_state = ObsState.ABORTED
                            obs.last_error_msg = 'MISSED: booking ended before TM could execute the observation.'
                            obs.last_error_dt = obs.last_update = now
                            self.save_metadata(obs)
                            if existing:
                                self._remove(existing)
                            self.observations.obs_list.append(obs)
                        elif existing is None or self.managed.get(obs.obs_id, {}).get('revision') != booking['revision']:
                            if existing:
                                self._remove(existing)
                            self.observations.obs_list.append(obs)
                        self.managed[obs.obs_id] = booking
                    except Exception as error:
                        self.fail(f'Booking {booking["id"]}: {error}')
                # Cancellation/rescheduling affects only pending database-owned work.
                for obs_id in list(self.managed):
                    obs = self.observations.get_obs_by_id(obs_id)
                    if obs_id not in incoming and obs_id not in self.admitted and obs and obs.obs_state == ObsState.EMPTY:
                        self._remove(obs)
                        self.managed.pop(obs_id, None)
                # Recover manual observations that were admitted before a restart too.
                for obs_id, claim in claims.items():
                    if (obs_id in incoming or claim['owner'] == self.owner or claim['released_at'] or utc(claim['deadline']) <= now
                            or self.observations.get_obs_by_id(obs_id) or self._other_process_running(claim['owner'])):
                        continue
                    try:
                        saved = self.load_metadata(obs_id)
                        if saved is None:
                            raise AdmissionError('Observation metadata is missing; automatic replay is disabled')
                        if saved.dsh_id != claim['dsh_id']:
                            raise AdmissionError('Archived dish does not match claim')
                    except Exception as error:
                        self.fail(f'Unresolved admission {obs_id}: {error}')
                        continue
                    self.observations.obs_list.append(saved)
                    if not self.terminal(saved):
                        self.recovering.add(obs_id)
                        self.recovery_owners[obs_id] = claim['owner']
                for obs_id in list(self.recovering):
                    obs = self.observations.get_obs_by_id(obs_id)
                    if obs and self.ready(obs):
                        self.urgent_release.add(obs_id)
                        action.set_obs_transition(obs=obs, transition=ObsTransition.ABORT,
                            error_message='Interrupted execution recovered after TM restart; automatic replay is disabled.')
                        self.recovering.discard(obs_id)
                for obs_id, previous in list(self.admitted.items()):
                    obs = self.observations.get_obs_by_id(obs_id)
                    if obs is None or self.terminal(obs):
                        continue
                    deadline = self.repository.tighten_deadline(obs, self.owner, now, self.guard)
                    if deadline < previous:
                        self.admitted[obs_id] = deadline
                        action.set_timer_action(Action.Timer(DEADLINE_PREFIX + obs_id,
                            max(1, int((deadline - now).total_seconds() * 1000)), obs))
                    if obs.obs_state == ObsState.IDLE and deadline > now and self.ready(obs):
                        action.set_obs_transition(obs=obs, transition=ObsTransition.ASSIGN_RESOURCES)
                self.status['pending_count'] = sum(obs.obs_state == ObsState.EMPTY
                    for obs in self.observations.obs_list if obs.obs_id in self.managed)
                if self.status['last_error'] is None:
                    self.status['last_success'] = now.isoformat()
                self.tm.oet.start_next_obs_timer(action)
            except Exception as error:
                self.fail(error)
            action.set_timer_action(Action.Timer(POLL_TIMER, 60000))
        return action

    def admit(self, obs, action, restart=False):
        with self.lock:
            try:
                now = self.clock()
                if self.observations.get_obs_by_id(obs.obs_id) is not obs:
                    return False
                if not self.ready(obs):
                    return False
                existing = self.load_metadata(obs.obs_id)
                if not restart and (existing is not None or obs.obs_id in self.recovering):
                    raise AdmissionError('Observation metadata already exists; refusing automatic replay')
                dish = self.tm.telmodel.dsh_mgr.get_dish_by_id(obs.dsh_id)
                if restart:
                    # Operator restarts must be rechecked too; never bypass DB outages.
                    deadline = self.repository.tighten_deadline(obs, self.owner, now, self.guard, dish.dig_id)
                else:
                    deadline = self.repository.claim(obs, self.managed.get(obs.obs_id), dish.dig_id,
                                                     self.owner, now, self.guard)
                self.admitted[obs.obs_id] = deadline
                action.set_timer_action(Action.Timer(DEADLINE_PREFIX + obs.obs_id,
                    max(1, int((deadline - now).total_seconds() * 1000)), obs))
                self.status['last_error'] = None
                return True
            except Exception as error:
                self.fail(error)
                return False

    def deadline(self, obs, action):
        with self.lock:
            if self.observations.get_obs_by_id(obs.obs_id) is obs and not self.complete(obs):
                self.urgent_release.add(obs.obs_id)
                action.set_obs_transition(obs=obs, transition=ObsTransition.ABORT,
                    error_message='Scheduling deadline reached; stopping ahead of resource handover.')
        return action

    def after_event(self, obs, transition, action):
        with self.lock:
            if (obs.obs_id not in self.admitted and obs.obs_id not in self.managed
                    and obs.obs_id not in self.recovery_owners and obs.obs_id not in self.recovering):
                return
            self.save_metadata(obs)
            if self.terminal(obs):
                self.recovering.discard(obs.obs_id)
                action.set_timer_action(Action.Timer(DEADLINE_PREFIX + obs.obs_id, Action.Timer.TIMER_STOP))
                # Persist the terminal state first. Reconciliation retries a
                # failed release without delaying hardware cleanup for a retry.
                try:
                    owner = self.recovery_owners.pop(obs.obs_id, self.owner)
                    self.repository.release(obs.obs_id, owner, self.clock())
                except Exception as error:
                    self.fail(error)
