from sdk.models.dsh import Feed
from sdk.models.target import TargetConfig, TargetScanSet
import pytest


@pytest.mark.parametrize('requested,expected', [(60.0,60),(12.0,12),(12.5,13),(.5,1),(61.0,31)])
def test_scan_durations_are_whole_second_bins_even_for_single_iterations(requested,expected):
    cfg = TargetConfig(obs_id='float-duration',tgt_idx=0,feed_type=Feed.H3T_1420,gain=27,
        center_freq=1430000000,bandwidth=1000000,sample_rate=2048000,
        integration_time=requested,spectral_resolution=4096)
    planned = TargetScanSet()
    planned.determine_scans(cfg.obs_id,cfg)
    assert planned.scan_duration == expected and type(planned.scan_duration) is int
    assert all(type(scan.duration) is int for scan in planned.scans)
    assert sum(scan.duration for scan in planned.scans) >= requested


def test_single_frequency_scan_remains_centered_on_target_config():
    cfg = TargetConfig(
        obs_id="obs001",
        tgt_idx=0,
        feed_type=Feed.LF_400,
        gain=45,
        center_freq=412_000_000,
        bandwidth=1_000_000,
        sample_rate=6_000_000,
        integration_time=60,
        spectral_resolution=100,
    )
    scans = TargetScanSet()

    scans.determine_scans("obs001", cfg)

    assert scans.freq_scans == 1
    assert len(scans.scans) == 1
    assert scans.scans[0].center_freq == 412_000_000
    assert scans.scans[0].start_freq == 409_000_000
    assert scans.scans[0].end_freq == 415_000_000


def test_multi_frequency_scan_keeps_expanded_range_tiling():
    cfg = TargetConfig(
        obs_id="obs001",
        tgt_idx=0,
        feed_type=Feed.LF_400,
        gain=45,
        center_freq=412_000_000,
        bandwidth=10_000_000,
        sample_rate=6_000_000,
        integration_time=60,
        spectral_resolution=100,
    )
    scans = TargetScanSet()

    scans.determine_scans("obs001", cfg)

    assert scans.freq_scans > 1
    assert scans.scans[0].center_freq != cfg.center_freq
