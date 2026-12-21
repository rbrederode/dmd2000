from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from sdk.env.events import ObsEvent
from sdk.ipc.action import Action
from sdk.models.comms import CommunicationStatus
from sdk.models.dsh import Capability, DishMode, DriverType, Feed, PointingState
from sdk.models.health import HealthState
from sdk.models.obs import ObsModel, ObsState, ObsTransition
from sdk.models.target import OffsetScan, PointingType
from obs import oet as oet_module
from obs.oet import ObservationExecutionTool


def _configured_resource_fixture():
    observation = SimpleNamespace(
        obs_id="obs-disconnected",
        dsh_id="dish001",
        tgt_idx=0,
        tgt_scan=0,
        obs_state=ObsState.IDLE,
        timeout_ms_config=60_000,
        scheduling_block_start=None,
    )
    target_config = SimpleNamespace(
        feed_type=Feed.H3T_1420,
        bandwidth=1_000_000.0,
        sample_rate=2_048_000.0,
        gain=37.0,
        spectral_resolution=2048,
        filter_bank=None,
    )
    target_scan = SimpleNamespace(
        center_freq=1_420_000_000.0,
        gain=37.0,
        freq_scan=0,
    )
    target_scan_set = SimpleNamespace(scan_duration=60)
    target = SimpleNamespace(pointing=PointingType.DRIFT_SCAN)

    observation.get_target_config_by_index = lambda _index: target_config
    observation.get_current_tgt_scan_set = lambda: target_scan_set
    observation.get_current_tgt_scan = lambda: target_scan
    observation.get_target_by_index = lambda _index: target

    dish = SimpleNamespace(
        dsh_id="dish001",
        dig_id="dig001",
        tgt_id="obs-disconnected-0",
        mode=DishMode.OPERATE,
        driver_type=DriverType.MD01,
        pointing_state=PointingState.READY,
    )
    digitiser = SimpleNamespace(
        dig_id="dig001",
        tm_connected=CommunicationStatus.NOT_ESTABLISHED,
        load_active=False,
        center_freq=target_scan.center_freq,
        bandwidth=target_config.bandwidth,
        sample_rate=target_config.sample_rate,
        gain=target_config.gain,
        scanning=False,
    )
    sdp_digitiser = SimpleNamespace(
        dig_id="dig001",
        center_freq=target_scan.center_freq,
        bandwidth=target_config.bandwidth,
        sample_rate=target_config.sample_rate,
        gain=target_config.gain,
        channels=target_config.spectral_resolution,
        filter_bank=target_config.filter_bank,
        scan_duration=target_scan_set.scan_duration,
        scanning={
            "obs_id": observation.obs_id,
            "tgt_idx": observation.tgt_idx,
            "freq_scan": target_scan.freq_scan,
        },
        load_active=False,
    )
    telescope = SimpleNamespace(
        dsh_mgr=SimpleNamespace(dish_store=SimpleNamespace(dish_list=[dish])),
        dig_store=SimpleNamespace(dig_list=[digitiser]),
        sdp=SimpleNamespace(
            sdp_id="sdp001",
            dig_store=SimpleNamespace(dig_list=[sdp_digitiser]),
        ),
    )

    oet = ObservationExecutionTool(
        telescope,
        SimpleNamespace(set_last_err=lambda message: message),
    )
    return oet, observation


def test_disconnected_digitiser_stays_configuring_until_timeout(monkeypatch):
    oet, observation = _configured_resource_fixture()
    monkeypatch.setattr(
        oet_module.Timer,
        "manager",
        SimpleNamespace(get_timers_by_name=lambda _name: []),
    )

    action = oet.process_obs_event(
        ObsEvent(obs=observation, transition=ObsTransition.CONFIGURE_RESOURCES)
    )

    transitions = [item.get_transition() for item in action.obs_transitions]
    config_timers = [
        item
        for item in action.timer_actions
        if item.get_name() == f"obs_configuring_timer:{observation.obs_id}"
    ]

    assert observation.obs_state == ObsState.CONFIGURING
    assert ObsTransition.READY not in transitions
    assert len(config_timers) == 1
    assert config_timers[0].get_timer_action() == observation.timeout_ms_config


@pytest.mark.parametrize('settings', [
    ('center_freq',), ('bandwidth',), ('sample_rate',), ('load_active',),
    ('center_freq', 'bandwidth', 'sample_rate'),
])
@pytest.mark.parametrize('token', ['AUTO', 'AUTO1'])
def test_auto_gain_waits_for_radio_setting_acknowledgements(monkeypatch, settings, token):
    oet, observation = _configured_resource_fixture()
    digitiser = oet.telmodel.dig_store.dig_list[0]
    digitiser.tm_connected = CommunicationStatus.ESTABLISHED
    target_config = observation.get_target_config_by_index(0)
    target_config.gain = token
    observation.auto_gain_cache = {}
    observation.get_current_tgt_scan().gain = 0.0
    digitiser.gain = 20.0
    expected = {key: getattr(digitiser, key) for key in settings}
    for key in settings:
        setattr(digitiser, key, True if key == 'load_active' else 0.0)

    sent = []

    def capture_config(old, new, action):
        sent.append(dict(new))
        return action

    oet.tm.update_dig_configuration = capture_config
    monkeypatch.setattr(oet_module.Timer, 'manager', SimpleNamespace(
        get_timers_by_keyword=lambda _name: [],
    ))

    assert oet.configure_resources(observation, Action()) is False
    assert 'gain' not in sent[-1]
    assert all(key in sent[-1] for key in settings)

    # A partial acknowledgement must not start calibration early.
    for index, (key, value) in enumerate(expected.items()):
        setattr(digitiser, key, value)
        assert oet.configure_resources(observation, Action()) is False
        if index < len(expected) - 1:
            assert 'gain' not in sent[-1]

    assert sent[-1]['gain'] == token
    assert not any(key in sent[-1] for key in settings)


@pytest.mark.parametrize(
    ("pointing_type", "pointing_state"),
    [
        (PointingType.DRIFT_SCAN, PointingState.SLEW),
        (PointingType.NON_SIDEREAL_TRACK, PointingState.SLEW),
        (PointingType.OFFSET_SCAN, PointingState.SLEW),
    ],
)
def test_off_target_dish_stays_configuring_until_pointing_is_ready(
    monkeypatch,
    pointing_type,
    pointing_state,
):
    oet, observation = _configured_resource_fixture()
    dish = oet.telmodel.dsh_mgr.dish_store.dish_list[0]
    digitiser = oet.telmodel.dig_store.dig_list[0]
    target = observation.get_target_by_index(observation.tgt_idx)
    dish.pointing_state = pointing_state
    digitiser.tm_connected = CommunicationStatus.ESTABLISHED
    target.pointing = pointing_type
    monkeypatch.setattr(
        oet_module.Timer,
        "manager",
        SimpleNamespace(get_timers_by_name=lambda _name: []),
    )

    action = oet.process_obs_event(
        ObsEvent(obs=observation, transition=ObsTransition.CONFIGURE_RESOURCES)
    )

    transitions = [item.get_transition() for item in action.obs_transitions]
    assert observation.obs_state == ObsState.CONFIGURING
    assert ObsTransition.READY not in transitions


@pytest.mark.parametrize('pointing', [PointingType.NON_SIDEREAL_TRACK, PointingType.OFFSET_SCAN])
def test_load_scan_can_become_ready_while_dish_is_slewing(monkeypatch, pointing):
    oet, observation = _configured_resource_fixture()
    dish = oet.telmodel.dsh_mgr.dish_store.dish_list[0]
    digitiser = oet.telmodel.dig_store.dig_list[0]
    sdp_digitiser = oet.telmodel.sdp.dig_store.dig_list[0]
    target_config = observation.get_target_config_by_index(observation.tgt_idx)
    target = observation.get_target_by_index(observation.tgt_idx)

    dish.pointing_state = PointingState.SLEW
    digitiser.tm_connected = CommunicationStatus.ESTABLISHED
    digitiser.load_active = True
    sdp_digitiser.load_active = True
    target_config.feed_type = Feed.LOAD
    target.pointing = pointing
    target.scan = SimpleNamespace(start=None, wait_for_start=False)
    monkeypatch.setattr(
        oet_module.Timer,
        "manager",
        SimpleNamespace(get_timers_by_name=lambda _name: []),
    )

    action = oet.process_obs_event(
        ObsEvent(obs=observation, transition=ObsTransition.CONFIGURE_RESOURCES)
    )

    transitions = [item.get_transition() for item in action.obs_transitions]
    assert ObsTransition.READY in transitions


@pytest.mark.parametrize(
    ("target_matches", "on_target", "feed_type", "expect_scanning"),
    [
        (False, False, Feed.LOAD, False),
        (True, False, Feed.H3T_1420, False),
        (True, False, Feed.LOAD, True),
        (True, True, Feed.H3T_1420, True),
    ],
)
def test_digitiser_scanning_is_gated_by_dish_target_and_load_feed(
    monkeypatch,
    target_matches,
    on_target,
    feed_type,
    expect_scanning,
):
    oet, observation = _configured_resource_fixture()
    dish = oet.telmodel.dsh_mgr.dish_store.dish_list[0]
    digitiser = oet.telmodel.dig_store.dig_list[0]
    sdp_digitiser = oet.telmodel.sdp.dig_store.dig_list[0]
    target_config = observation.get_target_config_by_index(observation.tgt_idx)

    dish.tgt_id = (
        f"{observation.obs_id}-{observation.tgt_idx}"
        if target_matches
        else "previous-target"
    )
    digitiser.tm_connected = CommunicationStatus.ESTABLISHED
    digitiser.scanning = {"obs_id": observation.obs_id, "tgt_idx": 99, "freq_scan": 0}
    target_config.feed_type = feed_type
    digitiser.load_active = feed_type == Feed.LOAD
    sdp_digitiser.load_active = feed_type == Feed.LOAD

    captured_dig_configs = []
    oet.is_on_target = lambda *_args: on_target if target_matches else None
    oet.tm.update_dsh_configuration = lambda _old, _new, action: action
    oet.tm.update_dig_configuration = lambda _old, new, action: (
        captured_dig_configs.append(new) or action
    )
    monkeypatch.setattr(
        oet_module.Timer,
        "manager",
        SimpleNamespace(get_timers_by_keyword=lambda _keyword: []),
    )

    oet.configure_resources(observation, Action())

    assert len(captured_dig_configs) == 1
    expected = (
        {
            "obs_id": observation.obs_id,
            "tgt_idx": observation.tgt_idx,
            "freq_scan": observation.get_current_tgt_scan().freq_scan,
        }
        if expect_scanning
        else False
    )
    assert captured_dig_configs[0]["scanning"] == expected


def test_disconnected_digitiser_aborts_instead_of_starting_scan():
    dish = SimpleNamespace(dsh_id="dish001", dig_id="dig001")
    digitiser = SimpleNamespace(
        dig_id="dig001",
        tm_connected=CommunicationStatus.NOT_ESTABLISHED,
    )
    telescope = SimpleNamespace(
        dsh_mgr=SimpleNamespace(dish_store=SimpleNamespace(dish_list=[dish])),
        dig_store=SimpleNamespace(dig_list=[digitiser]),
    )
    oet = ObservationExecutionTool(
        telescope,
        SimpleNamespace(set_last_err=lambda message: message),
    )
    observation = ObsModel(
        obs_id="obs-disconnected",
        dsh_id="dish001",
        obs_state=ObsState.READY,
    )

    action = oet.process_obs_event(
        ObsEvent(obs=observation, transition=ObsTransition.READY)
    )

    transitions = [item.get_transition() for item in action.obs_transitions]
    assert transitions == [ObsTransition.ABORT]
    assert ObsTransition.SCAN_STARTED not in transitions


def test_unhealthy_digitiser_updates_telescope_manager_last_error():
    dish = SimpleNamespace(
        dsh_id="dish001",
        dig_id="dig001",
        capability=Capability.OPERATE_FULL,
        mode=DishMode.STANDBY_FP,
    )
    digitiser = SimpleNamespace(
        dig_id="dig001",
        app=SimpleNamespace(health=HealthState.UNKNOWN),
    )
    telescope = SimpleNamespace(
        dsh_mgr=SimpleNamespace(
            dish_store=SimpleNamespace(dish_list=[dish]),
            tm_connected=CommunicationStatus.ESTABLISHED,
            app=SimpleNamespace(health=HealthState.OK),
        ),
        dig_store=SimpleNamespace(dig_list=[digitiser]),
    )
    tm_app = SimpleNamespace(last_err_msg=None, last_err_dt=None)
    tm = SimpleNamespace(app_model=tm_app)

    def set_last_err(message):
        tm.app_model.last_err_msg = message
        tm.app_model.last_err_dt = datetime.now(timezone.utc)
        return message

    tm.set_last_err = set_last_err
    oet = ObservationExecutionTool(telescope, tm)
    observation = SimpleNamespace(obs_id="obs-unhealthy", dsh_id="dish001")

    action = Action()
    assigned = oet.assign_resources(observation, action)

    transitions = [item.get_transition() for item in action.obs_transitions]
    assert assigned is False
    assert transitions == [ObsTransition.ABORT]
    assert tm.app_model.last_err_msg == (
        "Observation Execution Tool found Digitiser dig001, but it is not currently healthy. "
        "Health state UNKNOWN. Cannot assign digitiser to observation obs-unhealthy. "
        "Aborting observation."
    )
    assert tm.app_model.last_err_dt is not None


def test_assign_resources_snapshots_resolved_dish_location():
    dish = SimpleNamespace(
        dsh_id="dish001",
        dig_id="dig001",
        capability=Capability.OPERATE_FULL,
        mode=DishMode.STANDBY_FP,
        latitude=53.23409,
        longitude=-2.305533,
        height=78.0,
    )
    digitiser = SimpleNamespace(
        dig_id="dig001",
        app=SimpleNamespace(health=HealthState.OK),
    )

    class Allocations:
        def request_allocation(self, **_kwargs):
            return SimpleNamespace()

        def get_active_allocation(self, **_kwargs):
            return None

        def handle_resource_allocation(self, **_kwargs):
            return True

    telescope = SimpleNamespace(
        dsh_mgr=SimpleNamespace(
            dish_store=SimpleNamespace(dish_list=[dish]),
            tm_connected=CommunicationStatus.ESTABLISHED,
            app=SimpleNamespace(health=HealthState.OK),
        ),
        dig_store=SimpleNamespace(dig_list=[digitiser]),
        sdp=SimpleNamespace(
            tm_connected=CommunicationStatus.ESTABLISHED,
            app=SimpleNamespace(health=HealthState.OK),
        ),
        tel_mgr=SimpleNamespace(allocations=Allocations()),
    )
    observation = ObsModel(
        obs_id="obs-location",
        dsh_id="dish001",
        latitude=0.0,
        longitude=0.0,
        height=0.0,
    )
    oet = ObservationExecutionTool(telescope, SimpleNamespace())

    assigned = oet.assign_resources(observation, Action())

    assert assigned is True
    assert observation.latitude == dish.latitude
    assert observation.longitude == dish.longitude
    assert observation.height == dish.height
    assert ObsModel.from_dict(observation.to_dict()).height == dish.height


@pytest.mark.parametrize('feed', [Feed.H3T_1420, Feed.LOAD])
@pytest.mark.parametrize('pointing', [PointingType.OFFSET_SCAN, PointingType.FIVE_POINT_SCAN,
                                    PointingType.DRIFT_SCAN, PointingType.NON_SIDEREAL_TRACK])
@pytest.mark.parametrize('settings, expected', [({}, 5.0), ({'lead_seconds': 7.25}, 7.25)])
def test_only_sky_offset_scans_get_common_future_epoch(monkeypatch, pointing, feed, settings, expected, caplog):
    oet, observation = _configured_resource_fixture()
    observation.get_current_tgt_scan_set().scan_iterations = 1
    dig = oet.telmodel.dig_store.dig_list[0]
    dig.tm_connected = CommunicationStatus.ESTABLISHED
    target = observation.get_target_by_index(0)
    observation.get_target_config_by_index(0).feed_type = feed
    oet.telmodel.dsh_mgr.dish_store.dish_list[0].pointing_state = PointingState.SLEW if feed == Feed.LOAD else PointingState.READY
    target.pointing = pointing
    target.scan = OffsetScan(wait_for_start=True, **settings)
    dig.sdr_config = {'settle_seconds': 5.0}
    sent_dish, sent_dig = [], []
    def record_dish(old, new, action):
        sent_dish.append(new)
        return action
    def record_dig(old, new, action):
        sent_dig.append(new)
        return action
    oet.tm.update_dsh_configuration = record_dish
    oet.tm.update_dig_configuration = record_dig
    monkeypatch.setattr(oet_module.Timer, 'manager', SimpleNamespace(get_timers_by_keyword=lambda _: []))
    before = datetime.now(timezone.utc)
    assert oet.start_obs_scanning(observation, Action())
    instruction = sent_dig[-1]['scanning']
    if pointing == PointingType.OFFSET_SCAN and feed != Feed.LOAD:
        assert instruction['start_utc'] == sent_dish[-1]['scan_start']['start_utc']
        assert (target.scan.start-before).total_seconds() == pytest.approx(expected, abs=0.1)
        assert ('leaves no margin' in caplog.text) == (expected <= 5)
        # A second integration keeps the same epoch and does not re-arm DM.
        dig.scanning = instruction
        assert oet.start_obs_scanning(observation, Action())
        assert len(sent_dish) == 1
        assert sent_dig[-1]['scanning'] == instruction
    else:
        assert not sent_dish
        assert 'start_utc' not in instruction
        assert target.scan.start is None


def test_offset_load_sampling_continues_during_dish_acquisition(monkeypatch):
    oet, observation = _configured_resource_fixture()
    dish = oet.telmodel.dsh_mgr.dish_store.dish_list[0]
    dig = oet.telmodel.dig_store.dig_list[0]
    sdp_dig = oet.telmodel.sdp.dig_store.dig_list[0]
    observation.get_target_config_by_index(0).feed_type = Feed.LOAD
    target = observation.get_target_by_index(0)
    target.pointing = PointingType.OFFSET_SCAN
    target.scan = SimpleNamespace(start=None, wait_for_start=True)
    dish.pointing_state = PointingState.SLEW
    dig.tm_connected = CommunicationStatus.ESTABLISHED
    dig.load_active = sdp_dig.load_active = True
    dig.scanning = dict(sdp_dig.scanning)
    sent = []
    oet.tm.update_dig_configuration = lambda old, new, action: sent.append(new) or action
    monkeypatch.setattr(oet_module.Timer, 'manager', SimpleNamespace(get_timers_by_keyword=lambda _: []))

    assert oet.configure_resources(observation, Action())
    assert not sent
    assert target.scan.wait_for_start
    assert target.scan.start is None
