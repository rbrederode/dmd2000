from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from sdk.env.events import TimerEvent
from sdk.models.app import AppModel
from sdk.models.obs import ObsModel, ObsState, ObsTransition
from tm.tm import TelescopeManager


def test_configuring_timeout_returns_abort_action_and_records_error():
    telescope_manager = TelescopeManager.__new__(TelescopeManager)
    telescope_manager.app_model = AppModel(app_name="tm")
    telescope_manager.stop = lambda: None
    observation = ObsModel(
        obs_id="obs-config-timeout",
        obs_state=ObsState.CONFIGURING,
    )
    event = TimerEvent(
        id="config-timeout",
        name=f"obs_configuring_timer:{observation.obs_id}",
        user_ref=observation,
    )

    action = telescope_manager.process_timer_event(event)

    transitions = [item.get_transition() for item in action.obs_transitions]
    assert transitions == [ObsTransition.ABORT]
    assert action.obs_transitions[0].get_error_message() == telescope_manager.get_last_err_msg()
    assert telescope_manager.get_last_err_msg() == (
        "Telescope Manager observation obs-config-timeout configuration timeout "
        "occurred, aborting observation"
    )


@pytest.mark.parametrize("arrival_offset_seconds, remaining_ms, naive", [
    (30, 60_000, False),
    (-5, 25_000, False),
    (-5, 25_000, True),
    (-31, None, False),
])
def test_configuring_timeout_uses_arrival_plus_30_seconds(arrival_offset_seconds, remaining_ms, naive):
    telescope_manager = TelescopeManager.__new__(TelescopeManager)
    telescope_manager.app_model = AppModel(app_name="tm")
    telescope_manager.stop = lambda: None

    estimated_tgt_acq_dt = datetime.now(timezone.utc) + timedelta(seconds=arrival_offset_seconds)
    if naive:
        estimated_tgt_acq_dt = estimated_tgt_acq_dt.replace(tzinfo=None)
    dish = SimpleNamespace(tgt_acq_dt=estimated_tgt_acq_dt)
    telescope_manager.telmodel = SimpleNamespace(
        dsh_mgr=SimpleNamespace(get_dish_by_id=lambda dsh_id: dish)
    )
    observation = ObsModel(
        obs_id="obs-config-slewing",
        obs_state=ObsState.CONFIGURING,
        dsh_id="dish001",
        timeout_ms_config=10_000,
    )
    event = TimerEvent(
        id="config-timeout",
        name=f"obs_configuring_timer:{observation.obs_id}",
        user_ref=observation,
    )

    action = telescope_manager.process_timer_event(event)

    if remaining_ms is None:
        assert [item.get_transition() for item in action.obs_transitions] == [ObsTransition.ABORT]
        assert action.timer_actions == []
        return

    assert action.obs_transitions == []
    assert len(action.timer_actions) == 1
    timer = action.timer_actions[0]
    assert timer.get_name() == f"obs_configuring_timer:{observation.obs_id}"
    assert timer.get_echo_data() is observation
    # Processing time can reduce the estimate slightly before it is converted
    # to milliseconds, so allow a small scheduling margin.
    assert remaining_ms - 1000 <= timer.get_timer_action() <= remaining_ms

    # Reprocessing the timeout must retain the same absolute deadline.
    repeated_action = telescope_manager.process_timer_event(event)
    assert repeated_action.obs_transitions == []
    assert repeated_action.timer_actions[0].get_timer_action() <= timer.get_timer_action()
