"""Database scheduling through real TM/OET hooks, without hardware/network I/O."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from obs import oet as oet_module
from obs.ost import OSTStore
from obs.schedule import ScheduleRepository, ScheduleSynchronizer, AdmissionError, POLL_TIMER, DEADLINE_PREFIX
from sdk.env.events import ObsEvent, TimerEvent, ConfigEvent
from sdk.ipc.action import Action
from sdk.models.comms import CommunicationStatus
from sdk.models.dig import DigitiserModel
from sdk.models.dsh import DishModel, DishMode, Capability
from sdk.models.health import HealthState
from sdk.models.obs import ObsModel, ObsState, ObsTransition
from sdk.models.telescope import TelescopeModel
from tm import tm as tm_module

UTC = timezone.utc
NOW = datetime(2026, 12, 1, 12, 30, tzinfo=UTC)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    clock = [NOW]
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0] if tz else clock[0].replace(tzinfo=None)
    monkeypatch.setattr(oet_module, 'datetime', Frozen)
    monkeypatch.setattr(tm_module, 'datetime', Frozen)
    tm = tm_module.TelescopeManager.__new__(tm_module.TelescopeManager)
    tm.stop = lambda: None
    tm.telmodel = TelescopeModel()
    tm.app_model = tm.telmodel.tel_mgr.app
    tm.telmodel.get_scan_store_dir = lambda: str(tmp_path / 'metadata')
    tm.telmodel.sdp.app.arguments = {'scan_store_dir':str(tmp_path / 'metadata')}
    tm.telmodel.dsh_mgr.dish_store.dish_list = [DishModel(dsh_id='dish003', dig_id='dig003',
        mode=DishMode.OPERATE, capability=Capability.OPERATE_FULL)]
    tm.telmodel.dig_store.dig_list = [DigitiserModel(dig_id='dig003',tm_connected=CommunicationStatus.ESTABLISHED)]
    tm.telmodel.dsh_mgr.tm_connected = tm.telmodel.sdp.tm_connected = CommunicationStatus.ESTABLISHED
    for app in (tm.telmodel.dsh_mgr.app, tm.telmodel.sdp.app, tm.telmodel.dig_store.dig_list[0].app):
        app.health = HealthState.OK
    tm.oet = oet_module.ObservationExecutionTool(tm.telmodel, tm)
    tm.oet.stop_obs_scanning = Mock(return_value=True)
    tm.oet.release_resources = Mock(return_value=False)
    monkeypatch.setattr(ObsModel, 'save_fits_to_disk', lambda *args: True)
    store = OSTStore(tmp_path / 'ost.sqlite', clock=lambda:clock[0])
    with store.connection():
        pass
    scheduler = ScheduleSynchronizer(tm, ScheduleRepository(store.path), clock=lambda:clock[0])
    tm.schedule = scheduler
    source = json.loads((Path(__file__).resolve().parents[2]/'config/rotation/obs_solar_drive_1min.json').read_text())
    dish = dict(dsh_id='dish003',dig_id='dig003',driver_type='MD01',latitude=53.2,longitude=-2.3,height=80,diameter=3,fd_ratio=2)
    def book(start=1, hours=1, **changes):
        start = NOW.replace(minute=0) + timedelta(hours=start)
        data = dict(title='Solar schedule',dsh_id='dish003',start=start.isoformat(),
                    end=(start+timedelta(hours=hours)).isoformat(),observation=source)
        data.update(changes)
        return store.save(data,[dish],'operator')
    def due():
        booking = book()
        clock[0] = utc(booking['start']) + timedelta(minutes=10)
        action = scheduler.reconcile()
        obs = tm.telmodel.oda.obs_store.get_obs_by_id(booking['observation']['obs_id'])
        return booking, obs, action
    from obs.ost import utc
    return SimpleNamespace(tm=tm,store=store,scheduler=scheduler,clock=clock,book=book,due=due,dish=dish)


def transitions(action):
    return [t.get_transition() for t in action.obs_transitions]


def test_rolling_window_manual_preservation_revision_and_cancellation(runtime):
    r=runtime
    first=r.book(); r.book(start=49)
    r.book(start=4,observation=None)
    r.book(start=5,observation=None,type='MAINTENANCE')
    manual=ObsModel(obs_id='manual',scheduling_block_start=NOW+timedelta(hours=2),scheduling_block_end=NOW+timedelta(hours=3))
    r.tm.telmodel.oda.obs_store.obs_list.append(manual)
    action=r.scheduler.reconcile()
    assert len(r.tm.telmodel.oda.obs_store.obs_list)==2
    assert next(t for t in action.timer_actions if t.get_name()==POLL_TIMER).get_timer_action()==60000
    obs_id=first['observation']['obs_id']
    original=r.tm.telmodel.oda.obs_store.get_obs_by_id(obs_id)
    moved=r.store.save({'revision':1,'start':'2026-12-01T14:00:00Z','end':'2026-12-01T15:00:00Z'},[r.dish],'operator',first['id'])
    r.scheduler.reconcile()
    assert original is not None and r.tm.telmodel.oda.obs_store.get_obs_by_id(obs_id) is None
    replacement=r.tm.telmodel.oda.obs_store.get_obs_by_id(moved['observation']['obs_id'])
    assert replacement.scheduling_block_start.hour==14 and replacement.booking_id==first['id']
    r.store.cancel(first['id'],2,'operator');r.scheduler.reconcile()
    assert r.tm.telmodel.oda.obs_store.obs_list==[manual]
    r.clock[0]+=timedelta(hours=2);r.scheduler.reconcile()
    assert len(r.tm.telmodel.oda.obs_store.obs_list)==2 # Window rolls forward without any booking edits.


def test_booking_name_and_identity_are_attached_to_legacy_snapshots_and_metadata(runtime):
    r=runtime;booking=r.book(title='fdfdf')
    legacy=booking['observation'].copy()
    legacy['obs_id']='OST-'+booking['id']
    for item in legacy['targets'] + legacy['target_configs']:
        item['obs_id']=legacy['obs_id']
    legacy.pop('booking_id');legacy.pop('booking_title')
    with r.store.connection(write=True) as db:
        db.execute('UPDATE ost_reservations SET definition_json=? WHERE id=?',(json.dumps(legacy),booking['id']))
    r.scheduler.reconcile()
    obs=r.tm.telmodel.oda.obs_store.get_obs_by_id(legacy['obs_id'])
    assert obs.booking_id==booking['id'] and obs.booking_title=='fdfdf'
    assert obs.title==legacy['title'] and obs.title!='fdfdf'
    r.clock[0]=datetime.fromisoformat(booking['start'])
    r.tm.process_obs_event(ObsEvent(obs=obs,transition=ObsTransition.START))
    saved=r.scheduler.load_metadata(obs.obs_id)
    assert saved.booking_id==booking['id'] and saved.booking_title=='fdfdf'
    assert saved.title==legacy['title']


def test_readiness_late_start_atomic_claim_and_no_replay(runtime):
    r=runtime
    booking=r.book()
    r.clock[0]=NOW.replace(hour=13,minute=59,second=40) # Full plan cannot fit; useful seconds can run.
    r.tm.telmodel.sdp.tm_connected=CommunicationStatus.NOT_ESTABLISHED
    assert ObsTransition.START not in transitions(r.scheduler.reconcile())
    obs=r.tm.telmodel.oda.obs_store.get_obs_by_id(booking['observation']['obs_id'])
    assert obs.obs_state==ObsState.EMPTY
    r.tm.telmodel.sdp.tm_connected=CommunicationStatus.ESTABLISHED
    assert ObsTransition.START in transitions(r.scheduler.reconcile())
    action=r.tm.process_obs_event(ObsEvent(obs=obs,transition=ObsTransition.START))
    assert obs.obs_state==ObsState.IDLE and transitions(action)==[ObsTransition.ASSIGN_RESOURCES]
    assert r.scheduler.metadata_path(obs.obs_id).exists()
    with r.scheduler.repository.transaction() as db:
        claim=dict(db.execute('SELECT * FROM ost_claims WHERE obs_id=?',(obs.obs_id,)).fetchone())
    assert claim['booking_id']==booking['id'] and claim['revision']==1
    assert not any(k in claim for k in ('outcome','obs_state','completed'))
    assert r.tm.process_obs_event(ObsEvent(obs=obs,transition=ObsTransition.START)).obs_transitions==[]


def test_recheck_detects_cancellation_between_poll_and_start(runtime):
    r=runtime;booking,obs,_=r.due()
    # Model has the old revision. Cancel directly to reproduce a queued-start race.
    with r.store.connection(write=True) as db:
        db.execute("UPDATE ost_reservations SET status='CANCELLED',revision=2 WHERE id=?",(booking['id'],))
    assert r.tm.process_obs_event(ObsEvent(obs=obs,transition=ObsTransition.START)).obs_transitions==[]
    assert obs.obs_state==ObsState.EMPTY
    assert 'cancelled' in r.scheduler.status['last_error']
    r.scheduler.reconcile()
    assert r.tm.telmodel.oda.obs_store.get_obs_by_id(obs.obs_id) is None


def test_claim_is_unique_across_competing_tm_instances(runtime):
    r=runtime;booking,obs,_=r.due()
    def claim(owner):
        try:
            return r.scheduler.repository.claim(obs,booking,'dig003',owner,r.clock[0],5)
        except AdmissionError:
            return None
    with ThreadPoolExecutor(max_workers=2) as workers:
        results=list(workers.map(claim,['tm-one','tm-two']))
    assert sum(v is not None for v in results)==1


def test_database_outage_blocks_next_start_but_not_deadline_cleanup(runtime,tmp_path):
    r=runtime;_,obs,_=r.due()
    r.tm.process_obs_event(ObsEvent(obs=obs,transition=ObsTransition.START))
    # A different pending observation must not start from an old cached schedule.
    other=ObsModel(obs_id='manual-next',dsh_id='dish003',scheduling_block_start=r.clock[0],scheduling_block_end=r.clock[0]+timedelta(hours=2))
    r.tm.telmodel.oda.obs_store.obs_list.append(other)
    r.scheduler.repository.path=tmp_path/'missing.sqlite'
    r.scheduler.reconcile()
    assert r.tm.telmodel.oda.obs_store.get_obs_by_id(obs.obs_id) is obs
    assert r.tm.process_obs_event(ObsEvent(obs=other,transition=ObsTransition.START)).obs_transitions==[]
    assert not r.scheduler.repository.path.exists()
    obs.obs_state=ObsState.CONFIGURING
    r.clock[0]=r.scheduler.admitted[obs.obs_id]
    action=r.tm.process_timer_event(TimerEvent(id='deadline',name=DEADLINE_PREFIX+obs.obs_id,user_ref=obs))
    assert transitions(action)==[ObsTransition.ABORT]
    cleanup=r.tm.process_obs_event(ObsEvent(obs=obs,transition=ObsTransition.ABORT,error_message=action.obs_transitions[0].get_error_message()))
    assert r.tm.oet.stop_obs_scanning.called
    assert next(t for t in cleanup.timer_actions if t.get_name().startswith('obs_abort_timer')).get_timer_action()==0
    r.tm.process_obs_event(ObsEvent(obs=obs,transition=ObsTransition.RELEASE_RESOURCES))
    assert r.scheduler.load_metadata(obs.obs_id).obs_state==ObsState.ABORTED


def test_active_observation_finishes_and_persists_outcome_with_database_unavailable(runtime,tmp_path):
    r=runtime;_,obs,_=r.due()
    r.tm.process_obs_event(ObsEvent(obs=obs,transition=ObsTransition.START))
    obs.obs_state=ObsState.CONFIGURING;obs.obs_state=ObsState.READY;obs.obs_state=ObsState.SCANNING
    r.scheduler.repository.path=tmp_path/'missing.sqlite'
    def completed(current, action):
        current.tgt_idx=len(current.target_configs)
        return True
    r.tm.oet.complete_scan=completed
    action=r.tm.process_obs_event(ObsEvent(obs=obs,transition=ObsTransition.SCAN_COMPLETED))
    assert transitions(action)==[ObsTransition.RELEASE_RESOURCES]
    assert r.scheduler.load_metadata(obs.obs_id).tgt_idx==len(obs.target_configs)
    assert r.tm.oet.stop_obs_scanning.called


def test_no_schedule_database_is_created_on_startup_and_timer_keeps_retrying(runtime,tmp_path):
    r=runtime
    r.scheduler.repository.path=tmp_path/'missing'/'not-created.sqlite'
    action=r.scheduler.reconcile()
    assert not r.scheduler.repository.path.exists()
    assert r.scheduler.status['last_success'] is None and r.scheduler.status['last_error']
    assert any(t.get_name()==POLL_TIMER and t.get_timer_action()==60000 for t in action.timer_actions)


def test_cannot_start_from_corrupt_metadata_or_a_missing_metadata_claim(runtime):
    r=runtime;booking,obs,_=r.due()
    path=r.scheduler.metadata_path(obs.obs_id);path.parent.mkdir()
    path.write_text('{incomplete')
    assert not r.scheduler.admit(obs,Action())
    assert path.read_text()=='{incomplete'
    path.unlink()
    r.scheduler.repository.claim(obs,booking,'dig003','old-process',r.clock[0],5)
    assert not r.scheduler.admit(obs,Action())


def test_manual_observation_cannot_bypass_shared_digitiser_reservation(runtime):
    r=runtime
    other=dict(r.dish,dsh_id='dish004')
    r.store.save(dict(title='Other dish',dsh_id='dish004',start='2026-12-01T13:00:00Z',
                     end='2026-12-01T14:00:00Z'),[other],'operator')
    r.clock[0]=NOW.replace(hour=13,minute=10)
    obs=ObsModel(obs_id='manual',dsh_id='dish003',scheduling_block_start=r.clock[0],
                 scheduling_block_end=r.clock[0]+timedelta(hours=1))
    r.tm.telmodel.oda.obs_store.obs_list.append(obs)
    assert not r.scheduler.admit(obs,Action())
    assert 'dish004' in r.scheduler.status['last_error']


def test_missing_bookings_write_aborted_metadata_once_and_never_execute(runtime):
    r=runtime;booking=r.book();r.clock[0]+=timedelta(hours=3)
    action=r.scheduler.reconcile()
    obs_id=booking['observation']['obs_id']
    assert ObsTransition.START not in transitions(action)
    saved=r.scheduler.load_metadata(obs_id)
    assert saved.obs_state==ObsState.ABORTED and saved.last_error_msg.startswith('MISSED:')
    r.scheduler.reconcile()
    with r.scheduler.repository.transaction() as db:
        assert db.execute('SELECT count(*) FROM ost_claims').fetchone()[0]==1


def test_restart_restores_metadata_and_aborts_interrupted_work_without_replay(runtime):
    r=runtime;_,obs,_=r.due()
    r.tm.process_obs_event(ObsEvent(obs=obs,transition=ObsTransition.START))
    obs.obs_state=ObsState.CONFIGURING;r.scheduler.save_metadata(obs)
    r.tm.telmodel.oda.obs_store.obs_list=[]
    restarted=ScheduleSynchronizer(r.tm,r.scheduler.repository,clock=lambda:r.clock[0]);r.tm.schedule=restarted
    action=restarted.reconcile()
    assert ObsTransition.START not in transitions(action)
    assert transitions(action)==[ObsTransition.ABORT]
    restored=r.tm.telmodel.oda.obs_store.get_obs_by_id(obs.obs_id)
    assert restored.obs_state==ObsState.CONFIGURING
    r.tm.process_obs_event(ObsEvent(obs=restored,transition=ObsTransition.ABORT,error_message='Interrupted'))
    assert restarted.load_metadata(obs.obs_id).obs_state==ObsState.ABORTED
    assert r.tm.oet.stop_obs_scanning.called


def test_completed_metadata_prevents_reexecution_after_restart(runtime):
    r=runtime;_,obs,_=r.due()
    r.tm.process_obs_event(ObsEvent(obs=obs,transition=ObsTransition.START))
    obs.tgt_idx=len(obs.target_configs);r.scheduler.save_metadata(obs)
    r.tm.telmodel.oda.obs_store.obs_list=[]
    r.tm.schedule=ScheduleSynchronizer(r.tm,r.scheduler.repository,clock=lambda:r.clock[0])
    assert ObsTransition.START not in transitions(r.tm.schedule.reconcile())
    assert r.tm.telmodel.oda.obs_store.get_obs_by_id(obs.obs_id).tgt_idx==len(obs.target_configs)


def test_startup_waits_for_known_archive_before_checking_completed_metadata(runtime):
    r=runtime;_,obs,_=r.due()
    r.tm.process_obs_event(ObsEvent(obs=obs,transition=ObsTransition.START))
    obs.tgt_idx=len(obs.target_configs);r.scheduler.save_metadata(obs)
    directory=r.tm.telmodel.sdp.app.arguments['scan_store_dir']
    r.tm.telmodel.sdp.app.arguments={}
    r.tm.telmodel.oda.obs_store.obs_list=[]
    r.tm.schedule=ScheduleSynchronizer(r.tm,r.scheduler.repository,clock=lambda:r.clock[0])
    action=r.tm.schedule.reconcile()
    assert action.obs_transitions==[]
    assert 'archive directory is unknown' in r.tm.schedule.status['last_error']
    r.tm.telmodel.sdp.app.arguments={'scan_store_dir':directory}
    action=r.tm.schedule.reconcile()
    assert action.obs_transitions==[]
    assert r.tm.telmodel.oda.obs_store.get_obs_by_id(obs.obs_id).tgt_idx==len(obs.target_configs)


def test_manual_admission_respects_maintenance_and_shortens_for_next_booking(runtime):
    r=runtime
    future=r.book(start=2,observation=None,type='MAINTENANCE')
    manual=ObsModel(obs_id='manual',dsh_id='dish003',scheduling_block_start=r.clock[0],
                    scheduling_block_end=r.clock[0]+timedelta(hours=5))
    r.tm.telmodel.oda.obs_store.obs_list.append(manual)
    assert r.scheduler.admit(manual,Action())
    assert r.scheduler.admitted[manual.obs_id]==datetime.fromisoformat(future['start'])-timedelta(seconds=5)
    r.clock[0]=datetime.fromisoformat(future['start'])
    blocked=ObsModel(obs_id='blocked',dsh_id='dish003',scheduling_block_start=r.clock[0],scheduling_block_end=r.clock[0]+timedelta(hours=2))
    r.tm.telmodel.oda.obs_store.obs_list.append(blocked)
    assert not r.scheduler.admit(blocked,Action())


def test_new_booking_tightens_running_manual_deadline(runtime):
    r=runtime
    manual=ObsModel(obs_id='manual',dsh_id='dish003',scheduling_block_start=r.clock[0],
                    scheduling_block_end=r.clock[0]+timedelta(hours=5))
    r.tm.telmodel.oda.obs_store.obs_list.append(manual)
    assert r.scheduler.admit(manual,Action())
    earlier=r.book(start=1,observation=None,type='MAINTENANCE')
    action=r.scheduler.reconcile()
    expected=datetime.fromisoformat(earlier['start'])-timedelta(seconds=5)
    assert r.scheduler.admitted[manual.obs_id]==expected
    assert any(t.get_name()==DEADLINE_PREFIX+manual.obs_id for t in action.timer_actions)


def test_manual_injection_merges_and_cannot_overwrite_scheduled_observations(runtime):
    r=runtime;booking=r.book();r.scheduler.reconcile()
    scheduled=r.tm.telmodel.oda.obs_store.get_obs_by_id(booking['observation']['obs_id'])
    manual=ObsModel(obs_id='manual',dsh_id='dish003',scheduling_block_start=NOW+timedelta(hours=3),scheduling_block_end=NOW+timedelta(hours=4))
    r.tm.process_config(ConfigEvent(category='ODT',new_config={'_type':'ObsList','obs_list':[manual.to_dict()]}))
    assert len(r.tm.telmodel.oda.obs_store.obs_list)==2
    r.tm.process_config(ConfigEvent(category='ODT',new_config={'_type':'ObsList','obs_list':[]}))
    assert r.tm.telmodel.oda.obs_store.get_obs_by_id(scheduled.obs_id) is scheduled
    with pytest.raises(ValueError,match='through OST'):
        r.tm.process_config(ConfigEvent(category='ODT',new_config={'_type':'ObsList','obs_list':[scheduled.to_dict()]}))


def test_timer_resync_and_environment_isolation(runtime,monkeypatch):
    r=runtime;r.book()
    r.tm.get_args=lambda:SimpleNamespace(profile='unused')
    monkeypatch.setattr(tm_module.UIDriverList,'load_from_disk',Mock(side_effect=FileNotFoundError))
    monkeypatch.setattr(type(r.tm.telmodel.dig_store),'load_from_disk',Mock(side_effect=FileNotFoundError))
    assert any(t.get_name()==POLL_TIMER for t in r.tm.process_resync().timer_actions)
    assert len(r.tm.telmodel.oda.obs_store.obs_list)==1
    action=r.tm.process_timer_event(TimerEvent(id='poll',name=POLL_TIMER))
    assert any(t.get_name()==POLL_TIMER for t in action.timer_actions)
    isolated=ScheduleRepository(r.store.path,'test-only')
    assert isolated.read(r.clock[0])==([], {})


def manual_obs(r, identifier):
    return ObsModel(obs_id=identifier, dsh_id='dish003', scheduling_block_start=r.clock[0],
                    scheduling_block_end=r.clock[0]+timedelta(hours=4))


def test_upgrade_and_release_aborted_manual_claim_before_booking(runtime):
    r = runtime
    old = manual_obs(r, 'aborted-manual')
    old.obs_state = ObsState.ABORTED
    r.scheduler.save_metadata(old)
    with r.store.connection(write=True) as db:
        db.execute('''CREATE TABLE ost_claims (
            obs_id TEXT PRIMARY KEY, environment TEXT NOT NULL, booking_id TEXT,
            revision INTEGER, owner TEXT NOT NULL, claimed_at TEXT NOT NULL,
            dsh_id TEXT NOT NULL, dig_id TEXT NOT NULL, deadline TEXT NOT NULL,
            UNIQUE(environment,booking_id))''')
        db.execute('INSERT INTO ost_claims VALUES (?,?,?,?,?,?,?,?,?)',
                   (old.obs_id, r.store.environment, None, None, 'previous', NOW.isoformat(),
                    old.dsh_id, 'dig003', old.scheduling_block_end.isoformat()))
    booking, obs, action = r.due()
    assert ObsTransition.START in transitions(action)
    assert r.scheduler.admit(obs, Action())
    claims = r.scheduler.repository.read(r.clock[0])[1]
    assert claims[old.obs_id]['released_at'] == r.clock[0].isoformat()
    assert claims[obs.obs_id]['released_at'] is None
    assert claims[obs.obs_id]['booking_id'] == booking['id']
    assert r.scheduler.load_metadata(old.obs_id).obs_state == ObsState.ABORTED
    with pytest.raises(AdmissionError, match='already has'):
        r.scheduler.repository.claim(old, None, 'dig003', 'next', r.clock[0], 5)


@pytest.mark.parametrize('outcome', ['aborted', 'fault', 'complete'])
def test_terminal_event_releases_hold_but_keeps_receipt(runtime, outcome):
    r = runtime
    _, obs, _ = r.due()
    r.tm.process_obs_event(ObsEvent(obs=obs, transition=ObsTransition.START))
    if outcome == 'complete':
        obs.tgt_idx = len(obs.target_configs)
        r.scheduler.after_event(obs, ObsTransition.SCAN_COMPLETED, Action())
    else:
        transition = ObsTransition.ABORT if outcome == 'aborted' else ObsTransition.FAULT_OCCURRED
        r.tm.process_obs_event(ObsEvent(obs=obs, transition=transition))
    claim = r.scheduler.repository.read(r.clock[0])[1][obs.obs_id]
    assert claim['released_at'] == r.clock[0].isoformat()
    assert claim['deadline'] == r.scheduler.admitted[obs.obs_id].isoformat()
    assert r.scheduler.terminal(r.scheduler.load_metadata(obs.obs_id))


def test_release_retry_and_operator_restart_recheck(runtime, monkeypatch):
    r = runtime
    first = manual_obs(r, 'first')
    second = manual_obs(r, 'second')
    r.tm.telmodel.oda.obs_store.obs_list.append(first)
    assert r.scheduler.admit(first, Action())
    repo = r.scheduler.repository
    first.obs_state = ObsState.ABORTED
    with monkeypatch.context() as m:
        m.setattr(repo, 'release', Mock(side_effect=sqlite3.OperationalError('offline')))
        r.scheduler.after_event(first, ObsTransition.ABORT, Action())
    assert repo.read(NOW)[1]['first']['released_at'] is None
    r.scheduler.reconcile()
    assert repo.read(NOW)[1]['first']['released_at']
    repo.claim(second, None, 'dig003', 'another', NOW, 5)
    assert not r.scheduler.admit(first, Action(), restart=True)
    message = r.scheduler.status['last_error']
    assert all(s in message for s in ('second', 'dish003', 'dig003', repo.read(NOW)[1]['second']['deadline']))
    assert repo.read(NOW)[1]['first']['released_at']
    repo.release('second', 'another', NOW)
    assert r.scheduler.admit(first, Action(), restart=True)
    assert repo.read(NOW)[1]['first']['released_at'] is None


def test_running_foreign_tm_is_not_recovered_or_released(runtime, monkeypatch):
    r = runtime
    other = manual_obs(r, 'running')
    other.obs_state = ObsState.IDLE
    r.scheduler.save_metadata(other)
    owner = '999999:' + 'a'*32
    repo = r.scheduler.repository
    repo.claim(other, None, 'dig003', owner, NOW, 5)
    monkeypatch.setattr('obs.schedule.os.kill', lambda pid, signal: None)
    assert not transitions(r.scheduler.reconcile())
    assert r.tm.telmodel.oda.obs_store.get_obs_by_id(other.obs_id) is None
    repo.release(other.obs_id, 'wrong-owner', NOW)
    with pytest.raises(AdmissionError, match='running'):
        repo.claim(manual_obs(r, 'waiting'), None, 'dig003', r.scheduler.owner, NOW, 5)
    assert repo.read(NOW)[1]['running']['released_at'] is None


@pytest.mark.parametrize('metadata', ['missing', 'corrupt', 'different-dish'])
def test_unverified_archive_never_releases_foreign_hold(runtime, metadata):
    r = runtime
    old = manual_obs(r, 'unverified')
    repo = r.scheduler.repository
    repo.claim(old, None, 'dig003', 'previous', NOW, 5)
    if metadata == 'corrupt':
        path = r.scheduler.metadata_path(old.obs_id)
        path.parent.mkdir()
        path.write_text('{incomplete')
    elif metadata == 'different-dish':
        old.obs_state = ObsState.ABORTED
        old.dsh_id = 'dish004'
        r.scheduler.save_metadata(old)
    r.scheduler.reconcile()
    assert r.scheduler.status['last_error']
    assert repo.read(NOW)[1][old.obs_id]['released_at'] is None
    with pytest.raises(AdmissionError, match='unverified'):
        repo.claim(manual_obs(r, 'waiting'), None, 'dig003', r.scheduler.owner, NOW, 5)
