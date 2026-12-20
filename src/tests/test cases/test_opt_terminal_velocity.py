"""OPT terminal measurements must delegate to the existing profiler estimators."""
import json

import matplotlib
matplotlib.use('Agg')
from matplotlib import pyplot as plt
import numpy as np
import pytest
from scipy.special import erfc

from obs.terminal_velocity import measure_terminal_velocity, annotate_terminal_velocity
from sdp.channel_mask import ChannelFlag, empty_channel_flags, masked_values
from sdk.util import lab_profiler as lab


def record():
    velocity = np.linspace(-100.,150.,1001)
    power = .3 + np.random.default_rng(42).normal(0,.015,len(velocity))
    power += np.where(velocity >= 0., 2*erfc((velocity-65.)/8.), 0.)
    flags = empty_channel_flags(power.shape)
    flags[:30] = flags[-30:] = ChannelFlag.BANDPASS_EXCLUDED
    flags[850:853] = ChannelFlag.RFI_DETECTED
    power[850:853] = 100.  # This detached RFI must not become the terminal edge.
    return dict(velocity=velocity,power=power,channel_flags=flags,
                qa_settings=dict(noise_estimator='median_mad',window_frac=.15,smooth_window=9))


@pytest.mark.parametrize('method',['threshold','connected','erfc'])
def test_terminal_matches_shared_profiler_with_flags_limits_and_qa_policy(method):
    data = record()
    original = data['power'].copy()
    powers = np.ma.asarray(masked_values(data['power'],data['channel_flags'])).filled(np.nan)
    if method == 'erfc':
        expected = lab.fit_terminal_erfc(data['velocity'],powers,search_range=[0.,100.])
    else:
        estimator = lab.estimate_terminal_velocity if method == 'threshold' else lab.estimate_connected_terminal_velocity
        expected = estimator(data['velocity'],powers,-60.,100.,**data['qa_settings'])
    actual = measure_terminal_velocity(data,method,-60.,100.)
    assert actual == dict(expected,method=method,velocity_range_kms=[-60.,100.],source='observation')
    np.testing.assert_array_equal(data['power'],original)
    json.dumps(actual,allow_nan=False)
    figure, axis = plt.subplots()
    try:
        annotate_terminal_velocity(axis,actual)
        if actual['status'] in ('detected', 'fitted'):
            assert not axis.texts
            assert any('Terminal velocity' in line.get_label() for line in axis.lines)
        else:
            assert axis.texts[0].get_gid() == 'terminal-velocity'
    finally:
        plt.close(figure)


def test_negative_only_range_reports_no_positive_edge():
    result = measure_terminal_velocity(record(),'threshold',-80.,-10.)
    assert result['status'] == 'no_positive_velocity_range'
    assert result['velocity_lsr_kms'] is None


@pytest.mark.parametrize('method',['threshold','connected','erfc',None])
def test_reanalysis_only_measures_the_selected_aggregate(tmp_path,monkeypatch,method):
    from ui.opt_reanalysis import reanalyse
    from ui.opt_service import atomic_json
    import obs.terminal_velocity as module
    source,out=tmp_path/'source',tmp_path/'out'
    source.mkdir();out.mkdir()
    data=record()
    arrays={};labels=[];rows=[]
    for index in range(2):
        arrays.update({f'{index}_velocity':data['velocity'],f'{index}_power':data['power'],
                       f'{index}_channel_flags':data['channel_flags']})
        labels.append(dict(id=f'sky{index}',target_id=index,freq_scan=0,longitude=30.,latitude=0.,center_freq=1420e6,
                           qa_settings=data['qa_settings']))
        rows.append(dict(id=f'sky{index}',kind='SKY',target_id=index,freq_scan=0,views={}))
    np.savez_compressed(source/'native-spectra.npz',**arrays)
    atomic_json(source/'native-spectra.json',labels)
    atomic_json(source/'result.json',dict(observation='test',aggregates=rows,views={},warnings=[]))
    calls=[]
    original=module.measure_terminal_velocity
    def measure(*args,**kwargs):
        calls.append(args[0]['id'])
        return original(*args,**kwargs)
    monkeypatch.setattr(module,'measure_terminal_velocity',measure)
    settings=dict(baseline='none',baseline_vmin=-60.,baseline_vmax=100.,contours=None,contour_smoothing=0)
    request=dict(source_results=str(source),settings=settings)
    if method is not None:
        request['terminal_velocity']=dict(aggregate_id='sky0',method=method)
    result=reanalyse(request,out,lambda *args:None)
    assert calls == (['sky0'] if method else [])
    first,other=result['aggregates']
    assert 'terminal_velocity' not in other and 'velocity_terminal' not in other['views']
    assert 'velocity_terminal' not in result['views']
    if method:
        assert first['terminal_velocity']['method'] == method
        assert (out/first['views']['velocity_terminal']).read_bytes().startswith(b'\x89PNG')
        assert json.loads((out/'sky0-terminal-velocity.json').read_text()) == first['terminal_velocity']
    else:
        assert 'terminal_velocity' not in first


def test_local_edge_uncertainty_known_slope_and_amplitude_scaling():
    v = np.arange(10., 30.)
    power = 100. - 2*v
    result = lab.edge_statistical_uncertainty(v, power, 9, 19.5, 1., 10., 29.)
    assert result['uncertainty_status'] == 'estimated'
    assert result['edge_fit_channels'] == 8
    assert result['edge_fit_range_kms'] == [16., 23.]
    assert result['edge_slope'] == pytest.approx(-2.)
    assert result['velocity_statistical_error_kms'] == pytest.approx(.5)
    scaled = lab.edge_statistical_uncertainty(v, 7*power, 9, 19.5, 7., 10., 29.)
    assert scaled['velocity_statistical_error_kms'] == pytest.approx(.5)
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize('case', ['flat', 'rising', 'weak', 'gap', 'limits', 'noise'])
def test_local_edge_uncertainty_rejects_unsupported_estimates(case):
    v = np.arange(10., 30.)
    power = 100. - 2*v
    low, high, noise = 10., 29., 1.
    if case == 'flat':
        power[:] = 1.
    elif case == 'rising':
        power = -power
    elif case == 'weak':
        power = -.01*v
    elif case == 'gap':
        power[8] = np.nan  # Only one sample on the left; must not jump over it.
    elif case == 'limits':
        low, high = 19., 20.
    else:
        noise = None
    result = lab.edge_statistical_uncertainty(v, power, 9, 19.5, noise, low, high)
    assert result['velocity_statistical_error_kms'] is None
    assert result['uncertainty_status'] != 'estimated'
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize('method', ['threshold', 'connected'])
def test_edge_uncertainty_is_saved_and_annotated_for_native_and_scaled_plots(tmp_path, method):
    data = record()
    v = data['velocity']
    data['power'] = .3 + np.random.default_rng(42).normal(0, .015, len(v))
    data['power'] += np.where(v > 0, np.clip((65-v)*.2, 0, 4), 0)
    measurement = measure_terminal_velocity(data, method, -60., 100.)
    assert measurement['status'] == 'detected'
    assert measurement['uncertainty_status'] == 'estimated'
    assert measurement['velocity_statistical_error_kms'] > 0
    assert measurement['edge_slope'] < 0
    json.dumps(measurement, allow_nan=False)
    for scale in (1., 5.):
        figure, axis = plt.subplots()
        try:
            annotate_terminal_velocity(axis, measurement, amplitude_scale=scale)
            assert not axis.texts
            label = axis.lines[-1].get_label()
            assert '±' in label and 'approx. 1σ statistical' in label
            assert f"{measurement['velocity_statistical_error_kms']:.2f}" in label
            from obs.obs_display import save_velocity_figure
            save_velocity_figure(figure, axis, tmp_path / f'{method}-{scale}.png')
            assert label in [item.get_text() for item in axis.get_legend().get_texts()]
        finally:
            plt.close(figure)


def test_detected_edge_with_no_uncertainty_explains_it_on_plot():
    measurement = dict(status='detected', method='threshold', velocity_lsr_kms=12.,
                       velocity_statistical_error_kms=None)
    figure, axis = plt.subplots()
    try:
        annotate_terminal_velocity(axis, measurement)
        assert not axis.texts
        label = axis.lines[-1].get_label()
        assert 'uncertainty unavailable' in label
        assert '±' not in label
    finally:
        plt.close(figure)


@pytest.mark.parametrize('method', ['threshold', 'connected'])
def test_limited_edge_has_no_statistical_error(method):
    measurement = measure_terminal_velocity(record(), method, -60., 40.)
    assert measurement['status'] == 'edge_limited'
    assert measurement.get('velocity_statistical_error_kms') is None


def test_shared_threshold_uses_each_spectrums_own_uncertainty_noise():
    data = record()
    v, power = data['velocity'], data['power'].copy()
    power[850:853] = np.nan
    reference = lab.estimate_terminal_velocity(v, power, -60., 100.)
    reference['noise_rms_k'] *= 10  # Change reference scatter while retaining its threshold.
    actual = lab.estimate_connected_terminal_velocity(v, power, -60., 100., threshold_reference=reference)
    own = lab.estimate_connected_terminal_velocity(v, power, -60., 100.)
    assert actual['velocity_lsr_kms'] == own['velocity_lsr_kms']
    assert actual['uncertainty_noise_scatter'] == own['uncertainty_noise_scatter']
    assert actual['velocity_statistical_error_kms'] == own['velocity_statistical_error_kms']


@pytest.mark.parametrize('method', ['threshold', 'connected'])
def test_finely_sampled_wing_uses_velocity_span_for_slope(method):
    measurement = measure_terminal_velocity(record(), method, -60., 100.)
    assert measurement['status'] == 'detected'
    assert measurement['uncertainty_status'] == 'estimated'
    assert measurement['edge_fit_channels'] > 8
    low, high = measurement['edge_fit_range_kms']
    assert high-low <= 6.
    assert measurement['velocity_statistical_error_kms'] > 0


def test_limited_measurement_retains_explanation_inside_plot():
    figure, axis = plt.subplots()
    try:
        annotate_terminal_velocity(axis, dict(method='threshold', status='gap_limited',
            velocity_lsr_kms=None, last_above_threshold_velocity_kms=110.))
        assert not axis.lines
        assert 'gap limited' in axis.texts[0].get_text()
        assert 'last supported channel +110.00' in axis.texts[0].get_text()
    finally:
        plt.close(figure)
