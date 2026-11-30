from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
import threading

import pytest

from api import tm_dm
from dig.dig import Digitiser
from dsh.dm import DM
from sdk.env.events import TimerEvent
from sdk.models.dig import DigitiserModel
from sdk.models.dsh import DishMode, PointingState
from sdk.models.target import OffsetScan, PointingType, TargetModel
from sdk.util.convert import parse_start_utc
from sdk.models.app import AppModel
from sdk.models.comms import CommunicationStatus
from sdk.ipc.action import Action
from tm.tm import TelescopeManager


@pytest.mark.parametrize('value', [None, 123, '2026-11-30T12:00:00', 'invalid'])
def test_start_requires_explicit_timezone(value):
    with pytest.raises((ValueError, TypeError)):
        parse_start_utc(value)


def test_start_normalises_timezone():
    assert parse_start_utc('2026-11-30T13:00:00+01:00') == parse_start_utc('2026-11-30T12:00:00Z')


def dish_manager():
    target = TargetModel(obs_id='obs001', tgt_idx=0, pointing=PointingType.OFFSET_SCAN,
                         scan=OffsetScan(offset=-6., rate=.2, angle=90., wait_for_start=True))
    driver = SimpleNamespace(
        dsh_model=SimpleNamespace(mode=DishMode.OPERATE, pointing_state=PointingState.READY),
        get_target_tuple=lambda: ('obs001-0', target),
        get_pointing_state=lambda: driver.dsh_model.pointing_state,
        scan=Mock(),
    )
    manager = DM.__new__(DM)
    manager.stop = lambda: None
    manager.dish_drivers = {'dish001': driver}
    manager._get_dish_lock = lambda _: threading.RLock()
    manager._construct_rsp_to_tm = lambda **kwargs: SimpleNamespace(**kwargs)
    manager._send_status_adv_to_tm = Mock()
    return manager, driver, target


def arm(manager, start, **overrides):
    value = dict(obs_id='obs001', tgt_idx=0, start_utc=start.isoformat())
    value.update(overrides)
    return manager.process_tm_msg(None, {'entity': 'dish001'},
        dict(msg_type='req', action_code='set', property=tm_dm.PROPERTY_SCAN_START, value=value), None)


def test_dish_arms_without_moving_and_early_timer_waits():
    manager, driver, target = dish_manager()
    start = datetime.now(timezone.utc)+timedelta(seconds=2)
    action = arm(manager, start)
    assert action.msgs_to_remote[0].status == 'success'
    assert target.scan.start == start
    driver.scan.assert_not_called()
    timer = action.timer_actions[0]
    event = TimerEvent(id='start', name=timer.get_name(), user_ref=timer.get_echo_data())
    early = manager.process_timer_event(event)
    assert len(early.timer_actions) == 1
    driver.scan.assert_not_called()
    # A retry acknowledges the same arm without replacing its timer/epoch.
    duplicate = arm(manager, start)
    assert duplicate.msgs_to_remote[0].status == 'success'
    assert duplicate.timer_actions == []


@pytest.mark.parametrize('cancelled', [False, True])
def test_dish_starts_only_current_operating_target(cancelled):
    manager, driver, target = dish_manager()
    start = datetime.now(timezone.utc)-timedelta(seconds=.1)
    target.scan.start = start
    if cancelled:
        driver.dsh_model.mode = DishMode.STANDBY_FP
    event = TimerEvent(id='start', name='offset_start:dish001', user_ref={
        'dish_id': 'dish001', 'target_id': 'obs001-0', 'start_utc': start.isoformat()})
    manager.process_timer_event(event)
    assert driver.scan.call_count == (0 if cancelled else 1)
    assert target.scan.start == start  # Preserve the epoch, not handler execution time.


@pytest.mark.parametrize('invalid', ['late', 'wrong_target', 'slewing', 'different_pointing'])
def test_dish_rejects_unprepared_or_stale_start(invalid):
    manager, driver, target = dish_manager()
    start = datetime.now(timezone.utc)+timedelta(seconds=2)
    overrides = {}
    if invalid == 'late':
        start -= timedelta(seconds=3)
    elif invalid == 'wrong_target':
        overrides['tgt_idx'] = 1
    elif invalid == 'slewing':
        driver.dsh_model.pointing_state = PointingState.SLEW
    else:
        target.pointing = PointingType.FIVE_POINT_SCAN
    result = arm(manager, start, **overrides)
    assert result.msgs_to_remote[0].status == 'error'
    assert result.timer_actions == []
    driver.scan.assert_not_called()


def test_cancelled_epoch_cannot_be_restarted_by_queued_timer():
    manager, driver, target = dish_manager()
    start = datetime.now(timezone.utc)-timedelta(seconds=.1)
    target.scan.start = None
    result = manager.process_timer_event(TimerEvent(id='old', name='offset_start:dish001', user_ref={
        'dish_id': 'dish001', 'target_id': 'obs001-0', 'start_utc': start.isoformat()}))
    assert result.timer_actions == []
    driver.scan.assert_not_called()


def test_stop_mode_invalidates_pending_dish_epoch():
    manager, driver, target = dish_manager()
    start = datetime.now(timezone.utc)+timedelta(seconds=2)
    armed = arm(manager, start)
    driver.set_dish_mode = lambda mode: setattr(driver.dsh_model, 'mode', mode)
    manager.process_tm_msg(None, {'entity': 'dish001'}, {
        'msg_type': 'req', 'action_code': 'set', 'property': 'mode', 'value': DishMode.STANDBY_FP.value}, None)
    assert target.scan.start is None
    timer = armed.timer_actions[0]
    assert manager.process_timer_event(TimerEvent(id='old', name=timer.get_name(), user_ref=timer.get_echo_data())).timer_actions == []
    driver.scan.assert_not_called()


def digitiser():
    dig = Digitiser.__new__(Digitiser)
    dig.stop = lambda: None
    dig.dig_model = DigitiserModel(dig_id='dig001')
    dig.sdr = SimpleNamespace(stream_reset=Mock(return_value=0), start_sampling_at=Mock())
    dig._scan_samples_generation = 0
    dig._scan_samples_generation_lock = threading.Lock()
    return dig


def test_digitiser_prepares_future_sampling_and_gates_early_reads():
    dig = digitiser()
    start = datetime.now(timezone.utc)+timedelta(seconds=2)
    value = dict(obs_id='obs001', tgt_idx=0, freq_scan=0, start_utc=start.isoformat())
    dig.set_scanning(value)
    dig.sdr.start_sampling_at.assert_called_once_with(start.timestamp())
    generation = dig._current_scan_samples_generation()
    result = dig.process_timer_event(TimerEvent(id='early', name='scan_samples_1', user_ref=generation))
    assert len(result.timer_actions) == 1
    assert result.timer_actions[0].get_timer_action() > 1000
    dig.set_scanning(value)
    assert dig._current_scan_samples_generation() == generation
    assert dig.sdr.stream_reset.call_count == 1
    dig.set_scanning(False)
    stale = dig.process_timer_event(TimerEvent(id='old', name='scan_samples_1', user_ref=generation))
    assert stale.timer_actions == []


def test_digitiser_without_start_retains_immediate_behaviour():
    dig = digitiser()
    dig.set_scanning(dict(obs_id='obs001', tgt_idx=0, freq_scan=0))
    dig.sdr.start_sampling_at.assert_not_called()


def test_digitiser_rejects_missed_epoch_before_resetting():
    dig = digitiser()
    with pytest.raises(ValueError, match='already passed'):
        dig.set_scanning(dict(start_utc=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()))
    assert dig.dig_model.scanning is False
    dig.sdr.stream_reset.assert_not_called()


def test_stop_during_priming_cannot_reactivate_scheduled_sampling():
    dig = digitiser()
    entered, release, cancelled = threading.Event(), threading.Event(), threading.Event()
    def prepare(_epoch):
        entered.set()
        assert release.wait(2)
    dig.sdr.start_sampling_at = prepare
    dig._scan_transition_lock = threading.Lock()
    value = dict(obs_id='obs001', tgt_idx=0, freq_scan=0,
                 start_utc=(datetime.now(timezone.utc)+timedelta(seconds=5)).isoformat())
    arm_thread = threading.Thread(target=dig.set_scanning, args=(value,))
    arm_thread.start()
    assert entered.wait(2)
    def stop():
        dig.set_scanning(False)
        cancelled.set()
    stop_thread = threading.Thread(target=stop)
    stop_thread.start()
    try:
        release.set()
        assert cancelled.wait(2)
    finally:
        release.set()
        arm_thread.join(2)
        stop_thread.join(2)
    assert dig.dig_model.scanning is False
    assert dig.sdr.stream_reset.call_count == 2


def test_tm_scan_start_mapping_survives_api_validation():
    manager = TelescopeManager.__new__(TelescopeManager)
    manager.stop = lambda: None
    manager.app_model = AppModel(app_name='tm')
    manager.dm_api = tm_dm.TM_DM()
    manager.telmodel = SimpleNamespace(tel_mgr=SimpleNamespace(
        dm_connected=CommunicationStatus.ESTABLISHED,
        app=manager.app_model))
    start = (datetime.now(timezone.utc)+timedelta(seconds=2)).isoformat()
    action = manager.update_dsh_configuration({}, {'dsh_id': 'dish001', 'obs_id': 'obs001',
        'scan_start': {'obs_id': 'obs001', 'tgt_idx': 0, 'start_utc': start}}, Action())
    message = action.msgs_to_remote[0]
    manager.dm_api.validate(message.get_json_api_header())
    assert message.get_api_call()['value']['start_utc'] == start
