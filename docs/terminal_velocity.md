# Terminal velocity and emission-edge methods

In OPT's **Velocity** tab, clear **All SKY aggregates**, select an aggregate,
and choose a **Terminal velocity** method. The plot's **?** button explains the
methods alongside the other Velocity controls. Selecting a method updates the
individual plot using cached processed spectra; it does not replay the scans.
**No method** leaves terminal velocity unmeasured.

The three methods answer different questions:

| Method | What it reports | What selects the emission |
| --- | --- | --- |
| Threshold edge | Highest-velocity supported crossing of a noise threshold | Last positive-velocity run of at least 3 channels above threshold |
| Connected edge | First sustained return to that threshold after dominant emission | Strongest supported positive emission, followed toward higher velocity |
| Erfc wing fit | Midpoint of a fitted falling step | Automatically selected falling wing of strong positive emission |

Velocities are in **km/s LSRK** (the kinematic Local Standard of Rest). These
implementations measure the positive-velocity side only. They do not select a
negative edge automatically for other Galactic directions. A measured spectral
edge is not, by itself, proof of the physical Galactic tangent-point velocity.

## Which spectrum and range are used?

All methods use the selected observation aggregate after its applied interactive
baseline correction, with flagged, masked and nonfinite powers excluded. They
measure the observation even when a LAB survey comparison is displayed. LAB
beam size, offset search and peak scaling do not provide the terminal velocity;
LAB display scaling is also applied to the fitted curve when it is drawn.

The selected Velocity minimum and maximum restrict the analysis. Blank limits
use the available velocity range. Threshold and Connected search strictly
positive velocities within these limits; Erfc searches from the greater of zero
and the lower limit to the upper limit. An entirely nonpositive range produces
`no_positive_velocity_range`.

Threshold and Connected estimate noise from the **whole selected range**, which
can include negative velocities. Narrowing the range can therefore change the
threshold as well as the part of the emission being searched. A change of
baseline correction can also move the edge. Use consistent analysis settings
when comparing aggregates.

## Noise level and detection threshold

Threshold and Connected use the aggregate's saved pipeline QA policy. If no
policy was saved, the defaults are:

| Setting | Default | Meaning |
| --- | --- | --- |
| `noise_estimator` | `median_mad` | Median noise level and robust scatter |
| `window_frac` | `0.2` | Exclude approximately 20% of the selected native channel grid around the peak |
| `smooth_window` | `10` | Moving-average peak-location window; adjusted to an odd length and limited by available channels |
| Threshold multiplier | `3` | Add three noise scatters to the estimated noise level |
| Minimum emission run | `3` channels | Reject shorter above-threshold groups |

To obtain the noise samples, the code smooths only to locate the peak, excludes
its surrounding channel window, and takes the remaining usable **original**
channel powers within the selected range. The native grid retains flagged gaps;
it is not compressed to join channels across missing data. Exclusion boundaries
are clipped at the ends, so the excluded fraction is approximate.

With the default estimator:

```text
noise level L = median(noise samples)
MAD           = median(abs(noise samples - L))
noise scatter s = 1.4826 × MAD
threshold T   = L + 3 × s
```

MAD means median absolute deviation. The factor 1.4826 expresses its scatter on
a Gaussian-equivalent scale. If QA specifies `mean_rms`, the level is the mean
and the scatter is the population RMS deviation about that mean instead.
Neither estimator requires the baseline level to be zero.

The threshold is an **amplitude level**, not an SNR in dB and not a fraction of
the peak. The blue dashed median-noise-baseline line in the plot is not the
three-scatter threshold. For example, a level of −4 and scatter of 2 in the
spectrum's power units gives a threshold of **+2**, not −4 or +6.

The outside-of-peak samples are assumed to represent noise; they are not
independently verified to be line-free. Broad emission, another component or
baseline curvature outside the exclusion window can bias the noise estimate
and move a detection edge. Changing QA settings changes this policy; the
Terminal velocity dropdown does not expose a separate sigma or run-length control.

## Threshold edge: the highest supported crossing

1. Sort the spectrum by increasing velocity and keep usable positive-velocity
   channels within the selected limits.
2. Mark original powers **strictly greater than** `T` as above threshold.
3. Split them into consecutive runs. A below-threshold channel, a missing or
   flagged channel, or a velocity spacing greater than 1.5 times the median
   positive channel spacing separates runs.
4. Discard runs shorter than **3 channels** and choose the remaining run with
   the highest velocity. This need not contain the strongest peak.
5. Starting at that run's last channel, use the immediately following channel
   to locate the falling crossing by straight-line interpolation.

For a final above-threshold sample `(v1, P1)` and the next sample `(v2, P2)`:

```text
v_edge = v1 + (P1 - T) / (P1 - P2) × (v2 - v1)
```

For example, let `T = 2`, with three consecutive powers above threshold at
100, 101 and 102 km/s. If the power at 102 km/s is 3 and the power at
103 km/s is 1, the reported crossing is **102.5 km/s**.

A later isolated spike of one or two channels does not replace this edge.
However, a separate later group of **three or more** above-threshold channels
can replace it, even if it is weaker than the main emission. Threshold edge
does not require attachment to the main line. This is its key difference from
Connected edge.

The crossing uses original powers, not the smoothed peak-location guide.
Noise and spectral resolution affect it. A local approximate statistical
uncertainty is reported when the falling slope is sufficiently constrained
(see below); this is separate from an Erfc formal fit error. If coverage ends or a gap occurs immediately after the selected run,
the method reports a limit rather than inventing a crossing.

## Connected edge: follow the dominant emission

Connected uses the same noise threshold and minimum above-threshold run length,
but chooses and follows emission differently:

1. Split the positive search range at missing channels and large velocity gaps.
2. Within each segment, make a selection guide with a 3-channel median filter
   followed by a Gaussian filter of sigma `max(1 km/s, median channel spacing)`.
3. Among original above-threshold runs of at least 3 channels, choose the peak
   with the highest guide value. This identifies the dominant supported emission.
4. Walk from that peak toward higher velocity using **original powers**. Brief
   dips below threshold are allowed.
5. Confirm a return only when consecutive powers at or below `T` number at
   least **3 channels** and span at least **3 km/s** from first to last.
6. Report the interpolated crossing at the **start** of that confirmed return,
   not the velocity at which confirmation finally became possible. Stop there.

Both confirmation conditions must hold. At 1 km/s spacing, three channels span
only 2 km/s, so four are required to span 3 km/s. A brief two-channel dip followed
by renewed emission is bridged. Once a return is confirmed, a detached emission
island farther to the right is ignored.

Connected can therefore give a lower velocity than Threshold on a spectrum
with detached high-velocity emission. It may also return `edge_limited` when a
crossing is visible but there are too few channels afterward to confirm a
sustained return. It stops at gaps; it does not bridge missing data.

## Erfc wing fit: model the falling step

Erfc is the complementary error function. This method fits a smooth falling
step rather than looking for a crossing of the QA noise threshold:

```text
P(v) = B + A/2 × erfc((v - vt) / (sqrt(2) × w))
```

`B` is the fitted lower level, `A` the positive step amplitude, `vt` the reported
velocity, and `w` the Gaussian dispersion width in km/s. At `v = vt`, the fitted
power is `B + A/2`: **halfway down the fitted step**. The width is not a velocity
uncertainty. For the same smooth wing, its midpoint and its low noise-threshold
crossing can naturally have different velocities.

The browser selects the fit window automatically:

1. Divide usable samples in the nonnegative search range into segments at gaps
   larger than 1.5 times the median channel spacing; require at least 12 samples
   in a candidate segment.
2. Build the same median-then-Gaussian guide used for Connected selection.
   Estimate a tail level from the last 20% of the segment (at least 3 samples),
   with tail noise from the interquartile range divided by 1.349. Require peak
   contrast greater than five times that tail noise and a numerical floor.
3. After the guide's peak, locate its steepest falling slope. Estimate a width
   from the derivative's quarter-depth span, with a floor of 3 channel spacings.
   Select approximately 3.5 estimated widths before the slope and 5 after it,
   clipped to that segment. Choose the candidate segment with greatest contrast.
4. Fit `B`, `A`, `vt` and `w` to the **original, unsmoothed** samples in the
   selected window using bounded nonlinear least squares.

Erfc uses its own tail-selection and fit rules; it does **not** use the QA
three-scatter threshold. The fit requires at least 12 distinct usable velocity
samples and rejects large gaps in the fit window. It also rejects an
unconstrained result: for example, a midpoint too close to a window boundary,
a width pinned near its allowed bounds, or nonfinite covariance.

The plotted green curve shows the accepted fit. Its displayed `±` value is the
formal covariance error on `vt`. It does not include baseline, beam, component
selection or model uncertainty. Inspect whether a single falling step actually
represents the chosen wing; automatic selection can choose a strong transition
rather than the most extreme weak component.

## Statistical uncertainty for Threshold and Connected edges

A successful detection now estimates how intensity noise displaces its selected
threshold crossing:

```text
sigma_v = sigma_noise / abs(m)
```

Here `m` is the fitted local falling-edge slope in spectrum power units per
km/s, and `sigma_noise` is the noise scatter in those same power units. The
result is in km/s. This diagnostic does not change the detected velocity, the
threshold or the emission-selection rules. It applies to both Threshold and
Connected; Erfc retains its separate formal fit error.

### Noise and slope calculation

The noise scatter uses the QA policy described above: by default
`1.4826 × MAD` about the median of the selected noise samples, or population
RMS scatter about the mean when `mean_rms` is selected. It is **one** noise
scatter, not the three-scatter multiplier used to set the detection threshold.
The samples must represent emission-free noise for a meaningful uncertainty;
QA peak exclusion alone does not guarantee this.

The local slope is calculated as follows:

1. Start with the two original channels bracketing the interpolated crossing.
   Expand on each side within a half-width of **max(3 km/s, 3.5 times the
   median positive channel spacing)** about the crossing. This gives about
   seven or eight samples on coarse uniform grids and more on finely sampled
   spectra, so the slope fit retains a useful velocity span. Stop at a
   flagged/nonfinite sample, nonpositive velocity, the
   selected velocity limits, a nonincreasing coordinate or a spacing greater
   than 1.5 times the median positive channel spacing. Missing channels are
   never jumped over.
2. Require at least **five** samples, including at least two at/below the
   crossing velocity and two above it in velocity. Otherwise uncertainty is
   unavailable even if the original two-channel crossing was detected.
3. Fit a straight line to these original, unsmoothed powers with equal weights:

   ```text
   xbar = mean(v_i)
   Sxx  = sum((v_i - xbar)^2)
   m    = sum((v_i - xbar) × (P_i - mean(P))) / Sxx
   ```

4. Check that the fitted line is a supported falling slope. Compute its
   residual scatter `s_res = sqrt(sum(residual_i^2) / (N - 2))`, then
   `s_m = max(sigma_noise, s_res) / sqrt(Sxx)`. Require **m < -2 × s_m**.
   A flat, rising or weakly constrained slope is rejected. This is a practical
   quality check, not a calibrated confidence test for the selected edge.
5. Calculate `sigma_v = sigma_noise / abs(m)` and retain the slope, slope-error
   diagnostic, sample count and actual fitting range in the measurement JSON.

In the standalone LAB profiler, Connected can share an observation-derived
**detection threshold** with LAB. Each spectrum still uses its **own** estimated
noise scatter for this uncertainty, rather than borrowing the reference
spectrum's scatter.

For example, `sigma_noise = 2.5` and `m = -0.8` give
`sigma_v = 3.125 km/s`. An illustrative legend entry would read:

```text
Terminal velocity (Threshold edge): +96.05 ± 3.12 km/s (approx. 1σ statistical) · LSRK
```

This example is not a measurement of any particular observation. Multiplying
all spectrum powers by a positive display scale multiplies both noise and
slope by that scale, so their ratio and the velocity uncertainty stay the same.
The observation's LAB comparison therefore displays the same error as its
native-power plot.

### Interpretation and unavailable estimates

The value is an **approximate local 1σ statistical uncertainty**, conditional on
the selected component and a locally linear falling edge. The slope-error
check helps reject unsupported fits, but does not establish that the edge is
linear across all possible window sizes. Inspect the spectrum where the edge
has strong curvature or multiple components.

This estimate does not propagate uncertainty in the threshold, baseline fit,
velocity calibration, instrument response, correlated channel noise, or which
emission run was selected. It is not the standard error on the fitted slope,
nor a complete uncertainty on a physical Galactic terminal velocity. No
arbitrary half-channel error is added; spectral sampling/response limitations
must be assessed separately. A small statistical error can be below a channel
spacing without implying that the instrument resolves features that finely.

For a broader statistical assessment, simulations around an estimated underlying
profile can preserve channel correlations and rerun the full noise/threshold
and edge-selection procedure. Component changes and failed detections would
need to be reported alongside the velocity distribution. Such simulations are
not part of the current calculation.

The plot explicitly says **statistical uncertainty unavailable** for a detected
crossing with insufficient local support, invalid noise or an unconstrained
falling slope. A gap-limited or edge-limited detection remains a limit without
a symmetric error bar. Previously saved plots must be regenerated by selecting
the terminal method again (or changing away and back) to show the new result.

## Reading results and failures

A successful result draws a green dotted vertical line. Its velocity and uncertainty
appear once in the legend on the right, with no duplicate annotation inside the
plot. Unavailable measurements and coverage limits retain an explanation inside
the plot.
A failure or limit appears as text instead of a terminal-velocity line.

| Status | Meaning and useful next check |
| --- | --- |
| `detected` | Threshold or Connected found a crossing with the required support. |
| `fitted` | Erfc returned a constrained fitted midpoint and formal error. |
| `not_detected` | No qualifying above-threshold emission run; inspect signal, noise and limits. |
| `edge_limited` | Threshold lacks the following channel, or Connected cannot confirm a sustained return before coverage ends. Widen the upper velocity range if data permit. |
| `gap_limited` | A missing/flagged channel or large spacing interrupts the edge search. Inspect the flags and spectrum. |
| `no_positive_velocity_range` | The resolved upper limit is not above both zero and the lower limit. |
| `insufficient_noise_channels` / `zero_noise_rms` | The threshold cannot be estimated from the selected usable noise samples. |
| `insufficient_channels` | Too few samples, or unsuitable velocity coordinates, for Erfc selection or fitting. |
| `no_falling_edge` | No qualifying falling transition, or no positive fitted-step initial amplitude. |
| `gap_in_fit_window` | Erfc's selected fit samples contain a large velocity gap. |
| `fit_failed` / `unconstrained_edge` | The fit did not converge acceptably or lacks enough support to constrain the edge. |

For `edge_limited` and `gap_limited`, the annotation gives the last supported
above-threshold channel. Treat that as a coverage/support limit, not as a
measured crossing or a formal error bar.

## Saved measurements and implementation

The results export contains `<aggregate-id>-terminal-velocity.json` and the
annotated plot. The JSON records the method, status, observation source,
selected velocity range and method-specific diagnostics. Threshold methods also
retain noise level, scatter, threshold and support counts. Successful detections
also include `velocity_statistical_error_kms` (null when unavailable),
`uncertainty_method`, `uncertainty_status`, `uncertainty_noise_scatter`,
`edge_slope`, `edge_slope_error`, `edge_fit_channels` and `edge_fit_range_kms`.
Uncertainty statuses include `estimated`, `insufficient_local_channels`,
`invalid_noise`, `unconstrained_falling_slope` and `invalid_uncertainty`.
Slope units are power units per km/s; `uncertainty_noise_scatter` uses power
units. These fields describe the uncertainty fit, not the emission-run length.
No crossing-uncertainty fields are added for unsuccessful detections.

Erfc retains the fit
window, fitted parameters and formal errors when successful. Legacy JSON keys
such as `noise_rms_k` and `threshold_k` also occur for observation powers in
native units; their names do not imply that those powers were calibrated to kelvin.

The browser wrapper is [terminal_velocity.py](../src/obs/terminal_velocity.py).
The estimators and Erfc selector are in
[lab_profiler.py](../src/sdk/util/lab_profiler.py), and shared noise estimation
and QA channel selection are in
[spectral_metrics.py](../src/sdp/spectral_metrics.py).
See [the OPT guide](opt.md) for the workspace and
[baseline subtraction](observation_baseline.md) for spectral preparation.
