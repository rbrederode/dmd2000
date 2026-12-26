# Automatic wind stow

Dish Manager (DM) checks weather on each dish driver timer event, including
when running headless. With the checked-in **distribution** settings, DM
requests `STOW` for eligible dishes if the **mean wind exceeds 10 m/s** or
**at least four readings exceed 10 m/s** in the rolling **30-second** window.
Loss of weather data and high precipitation can trigger the same response.
An observation does not need to be running.

> **Check the weather source before interpreting these rules.** The
> [distribution launch entries](../src/config/distribution/LaunchConfig.json)
> for both `ws001` and `ws002` pass `--sim calm`. This overrides the saved
> `sim_mode: off`. When launched this way, the stations generate wind speeds
> between 0 and 7 m/s, regardless of actual wind. Check the running station's
> simulation mode and sensor data. A clear alarm on simulated data gives no
> indication of actual wind conditions.

## How DM decides

DM loads `src/config/<profile>/WeatherStationList.json` at startup and on
RESYNC. The values below come from the
[distribution settings](../src/config/distribution/WeatherStationList.json).
Other profiles can differ. Saving a configuration change leaves the running
policy unchanged until DM reloads it. See [weather settings](web_api.md)
for the RESYNC requirements.

With `weather_enabled` set to `true`, **any one** of these conditions triggers
the alarm. With monitoring disabled, DM skips both alarm and clearance checks.

| Condition | Distribution rule | Configuration |
| --- | --- | --- |
| Sustained wind | Arithmetic mean of available wind readings **> 10.0 m/s** | `threshold_wind_avg` |
| Gust samples | **> 3** readings individually **> 10.0 m/s** | `threshold_wind_count`, `threshold_wind_gust` |
| Missing weather | No weather records in the window once at least **30 seconds** have elapsed since DM loaded the weather configuration | `threshold_timeout` |
| Precipitation | Arithmetic mean of available precipitation readings **> 10.0 mm** | `threshold_precipitation` |

### What counts in the window

- DM uses the station observation timestamp (`obs_time`). A reading exactly
  30 seconds old still counts. The 60-second `summary_window` and 300-second
  `retention_period` serve different purposes and do not set the alarm window.
- DM pools readings from **all reporting stations**. Each reading has equal
  weight, so a station reporting more often contributes more to the mean.
  The per-station values in Status can differ from the combined alarm values.
- Gust samples need not be consecutive. Four high readings during one gust
  count as four. Exactly 10.0 m/s contributes to the mean but does not count
  as a gust sample. There is no separate instantaneous maximum-speed trip.
- The startup grace period applies only to missing data. DM evaluates the
  available readings immediately, even with a partially filled window.
- Missing wind or precipitation fields are excluded from their respective
  averages. An empty set of values gives a mean of zero. A recent weather
  record with no wind value still counts for the timeout. One reporting
  station, including a simulated one, can therefore mask loss of another.

For example, assuming no other alarm condition, three readings of 12 m/s
and 27 readings of 5 m/s give a mean of 5.7 m/s and no stow. A fourth high
reading in the window trips the gust rule. Conversely, a single 12 m/s
reading in an otherwise empty window trips the mean rule immediately.

The [daily weather analysis](ws_analysis.md) reports distinct gusts and
`time_above_threshold` per station. The live `gust_count` counts individual
readings in the rolling window. The separate `time_in_wind_stow` column
replays the pooled wind and timeout rules using logged timestamps. The
weather logs omit precipitation, so rain alarms cannot be reconstructed.

## Which dishes move and what happens next

1. While the alarm is active, DM checks every managed dish driver. It skips
   dishes in `STOW`, `MAINTENANCE`, `SHUTDOWN` or `STARTUP`. Only drivers with
   `OPERATE_FULL` or `OPERATE_DEGRADED` capability qualify. The dish's
   `ws_id` does not restrict this decision to one station.
2. DM sets the dish's `weather_alarm` flag and requests `STOW`. The driver
   clears its target, stops motion and requests the configured stow altitude
   while retaining the current azimuth if known. Otherwise it uses the
   configured stow azimuth. For [distribution dish003](../src/config/distribution/DishList.json)
   the MD01 stow altitude is **84°**. Confirm actual pointing and driver
   status separately, as an alarm can be raised even if the command fails.
3. On the transition to active, DM sends a weather alarm status update to
   Telescope Manager (TM). TM requests an abort for observations in
   `CONFIGURING`, `READY` or `SCANNING` on dishes reporting an active alarm.
4. On the first enabled check with all conditions clear, DM clears the flags
   on affected dishes and requests `STANDBY_FP`. There is no additional
   hold-down period or separate reset threshold. DM reports the transition
   to TM. Clearing the alarm does not resume aborted observations.

## Identify the trigger after a stow

From the repository root on the DM host, inspect the alarm transition and
the metrics immediately below it. Use the rotated file for an earlier UTC day.

```bash
grep -A 20 'WeatherAlarm transition state=ACTIVE' "${DMD_LOG_DIR:-logs}/alarm/dm.log"
grep -Ei 'WeatherStationList alarm triggered|failed to set STOW|weather alarm is ON' "${DMD_LOG_DIR:-logs}/app/dm.log"
```

Look for `wind_avg_triggered`, `gust_count_triggered`, `timeout_triggered`
and `precipitation_triggered`. The flag `gust_triggered=True` alone means at
least one high sample was seen. DM recomputes the metrics when logging the
transition, so cross-check the timestamped trigger warning in the application
log if the window changed. TM's generic abort message alone cannot identify
the cause.

## Implementation references

- [Weather station input and simulation](../src/ws/ws.py) — `process_timer_event` and `_generate_weather`
- [Weather policy](../src/sdk/models/ws.py) — `WeatherStationList.get_alarm_metrics` and `alarm`
- [Dish Manager](../src/dsh/dm.py) — `_process_weather_alarm`, `_revert_weather_alarm` and `_log_alarm_event`
- [Dish driver](../src/dsh/drivers/driver.py) — `_stow`
- [Telescope Manager](../src/tm/tm.py) and [active observation states](../src/sdk/models/obs.py)
