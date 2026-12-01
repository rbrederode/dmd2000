from datetime import datetime, timezone

from sdk.models.scan import ScanModel, ScanState, ScanType
from obs.scan import Scan
import json
import numpy as np


def test_equivalent_load_calibration_accepts_float_duration_in_saved_metadata(tmp_path):
    model = ScanModel(obs_id='old-calibration',tgt_idx=0,freq_scan=0,scan_iter=0,
        scan_type=ScanType.LOAD,dig_id='dig001',duration=60,sample_rate=8,
        spectral_resolution=4,center_freq=1430000000,gain=50,load=True,status=ScanState.COMPLETE,
        read_start=datetime(2026,11,30,14,41,30,tzinfo=timezone.utc))
    saved = Scan(model)
    saved.spr[:] = np.arange(240).reshape(60,4)
    saved.save_to_disk(str(tmp_path))
    metadata = next(tmp_path.glob('*-meta.json'))
    legacy = json.loads(metadata.read_text()); legacy['duration'] = 60.0
    metadata.write_text(json.dumps(legacy))
    original = metadata.read_bytes()
    probe = Scan(ScanModel(obs_id='new-observation',tgt_idx=0,freq_scan=0,
        scan_type=ScanType.LOAD,dig_id='dig001',duration=60,sample_rate=8,
        spectral_resolution=4,center_freq=1430000000,gain=50,load=True,status=ScanState.COMPLETE))
    equivalent = probe.find_equiv_scan(str(tmp_path),ScanType.LOAD)
    assert equivalent is not None
    assert equivalent.scan_model.obs_id == 'old-calibration'
    assert equivalent.scan_model.duration == 60 and type(equivalent.scan_model.duration) is int
    assert equivalent.loaded_secs == [True]*60
    np.testing.assert_allclose(equivalent.spr,saved.spr)
    assert metadata.read_bytes() == original


def test_find_equiv_scan_returns_none_for_missing_input_dir(tmp_path):
    missing_dir = tmp_path / "samples"

    scan = Scan(
        scan_model=ScanModel(
            obs_id="obs001",
            tgt_idx=0,
            freq_scan=0,
            scan_type=ScanType.SKY,
            dig_id="dig001",
            created=datetime.now(timezone.utc),
            start_idx=0,
            duration=60,
            sample_rate=2.4e6,
            spectral_resolution=1024,
            center_freq=1420.4e6,
            gain=10.0,
            load=False,
            status=ScanState.COMPLETE,
            last_update=datetime.now(timezone.utc),
        )
    )

    result = scan.find_equiv_scan(input_dir=str(missing_dir), scan_type=ScanType.LOAD)

    assert result is None
    assert not missing_dir.exists()
