# Weather log analysis

From the repository root, run:

```bash
python src/ws/analysis.py logs/weather \
  --threshold_wind_gust 10 --threshold_wind_avg 10 \
  --threshold_wind_count 3 --rolling_window 30 \
  --output weather_daily.csv
```

The tool uses only the Python standard library. It reads current logs, dated
plain logs and daily ZIP archives directly, without extracting them. Supply
one or more directories or file paths; directories are scanned without recursion.
You can also run it as `PYTHONPATH=src python -m ws.analysis ...`.

## Wind stow settings

The example uses the checked-in distribution settings. The tool does not
read a running station's configuration. Supply the values you want to model.

| Option | Meaning | Default |
| --- | --- | --- |
| `--threshold_wind_gust` | Wind speed in m/s above which a reading counts as a gust sample | Required. The former `--threshold` remains an alias. |
| `--threshold_wind_avg` | Mean wind speed limit in m/s | 10 |
| `--threshold_wind_count` | Number of gust samples that must be exceeded | 3 (alarm on the fourth) |
| `--rolling_window` | Positive whole seconds for both the alarm window and missing-data timeout, called `threshold_timeout` in DM | 30 |

## Date range

To restrict the CSV to a date range, pass `--start_date` and/or `--end_date`:

```bash
python src/ws/analysis.py logs/weather --threshold_wind_gust 10 \
  --start_date 2026-10-10 --end_date 2026-10-20 --output weather_daily.csv
```

Dates must use `YYYY-MM-DD`. Both boundaries include the entire specified UTC
day. Omitting `--start_date` includes the earliest available readings; omitting
`--end_date` includes readings through today's UTC date. Either argument can be
used alone. The aliases `--start-date` and `--end-date` are also accepted. A start
date after the effective end date is rejected. A range with no readings produces
a CSV containing the two settings rows and the daily column headings.

Filtering uses the date of each recorded timestamp. Input files are still read
and validated, including earlier readings that establish whether a gust was
already active at the start boundary. Such a gust remains attributed to its
original starting day, so it is not counted again inside the selected range.

## Input files

Input defaults to UTF-8. For older single-byte logs, use `--encoding latin-1`
(or the known source encoding, such as `cp1252`). This applies to both plain
logs and ZIP contents; CSV output remains UTF-8. For example, from `src`:

```bash
python ws/analysis.py ../logs/weather --threshold_wind_gust 5 --encoding latin-1 --output daily_weather.csv
```

Decoding errors report the file, ZIP member where applicable, and line number.
The tool does not discard or replace undecodable bytes. Choosing an encoding
does not change which log row formats the parser supports.

Each data row represents one station on one selected UTC day, sorted by date then station.
Rerunning replaces the CSV, so changing the alarm settings rebuilds the results from
the original data. A parse or archive error leaves an existing CSV intact and
reports the source of the failure. Readings are sorted by recorded UTC time,
including logs with backward clock jumps; detected jumps produce warnings.
Exact duplicate timestamp/station/wind records from overlapping inputs count
once. Sorting uses a temporary SQLite database on disk to keep memory bounded,
and opens one input stream at a time. Temporary disk space must accommodate
the imported readings and sorting; the database is removed when processing ends.

Directory scans ignore hidden files, including macOS `._` metadata sidecars.
ZIP readers also ignore hidden members and `__MACOSX` metadata. Leading NUL
padding found in a log is removed with a source/line warning before parsing the
remaining reading. Padding does not count as a sample and cannot restore lost
data. Other malformed readings still fail analysis rather than being skipped.
If you accept omitting malformed readings, add `--skip-invalid-lines`. Each
skipped row is reported with its source and line number; it does not contribute
to sample counts or statistics, and it leaves gust state unchanged. Decoding
errors still stop processing. For example, from `src`:

```bash
python ws/analysis.py ../logs/weather --threshold_wind_gust 5 --skip-invalid-lines --output daily_weather.csv
```

## CSV layout

Rows 1 and 2 record the four wind settings used for the calculation,
including defaults. For the distribution example above they contain

```csv
threshold_wind_gust,threshold_wind_avg,threshold_wind_count,rolling_window
10.0,10.0,3,30
```

In Excel or Google Sheets, start the table or filter at **row 3**, which
contains the daily headings. Data starts at row 4. For a programmatic
import, skip the first two rows before reading the daily headings.

### Daily CSV columns

| Column | Meaning |
| --- | --- |
| `date` | UTC date, `YYYY-MM-DD` |
| `weather_station_id` | Station identifier, e.g. `ws001` |
| `sample_count` | All recorded polls, including polls with missing wind |
| `min_wind_m_s` | Minimum valid wind speed |
| `max_wind_m_s` | Maximum valid wind speed |
| `avg_wind_m_s` | Arithmetic mean of valid wind readings |
| `time_of_max_wind_utc` | UTC time of the earliest maximum, `HH:MM:SS.sss` |
| `readings_above_threshold` | Count of valid readings strictly above the threshold |
| `time_above_threshold` | Total elapsed time in gusts during the UTC day, `HH:MM:SS.sss` |
| `time_in_wind_stow` | Estimated combined alarm duration for the UTC day, `HH:MM:SS.sss`. Shared across station rows. |
| `gust_count` | Number of gust starts on this day |
| `first_reading_datetime_utc` | First poll, ISO datetime with `+00:00` |
| `last_reading_datetime_utc` | Last poll, ISO datetime with `+00:00` |

## Interpreting the two durations

### Shared stow time

`time_in_wind_stow` estimates when [Dish Manager would request a weather
stow](wind_stow.md) with monitoring enabled. It pools all stations in the
input. **Use one value per UTC date** when totalling stow time across days.
Adding the station rows together would double-count the same alarm.

The replay checks the rolling window whenever records arrive or expire.
It counts elapsed time while any of these conditions holds, counting
overlapping alarms only once.

- The arithmetic mean of available wind speeds exceeds `threshold_wind_avg`.
- More than `threshold_wind_count` samples exceed `threshold_wind_gust`.
  Consecutive high samples count individually, even within one gust.
- The window contains no weather records. A poll with missing wind counts
  as a record but contributes no wind speed. A gap in log coverage can
  therefore appear as a timeout even when the station was operating.

Timing ends when all three conditions clear. For example, with the settings
above, four high readings at seconds 1, 2, 3 and 4 amid otherwise calm
readings can keep the gust alarm active from second 4 to second 31, when
the first high reading expires. This contributes 27 seconds if the mean
remains below the limit throughout.

The replay spans the first to last supplied poll, carries the window across
UTC midnight and splits durations at midnight. Date filters apply after
replay. As with other columns, days without any polls have no CSV row.
For complete boundary days, include surrounding logs. The weather logs
provide recording times but omit precipitation, delivery to DM, driver
poll times and dish state. This estimate cannot establish physical stow
time or precipitation alarms. Use the DM alarm log for recorded transitions.

### Per-station time above the gust threshold

A gust begins when wind first exceeds the threshold and ends when it drops
below it. A reading equal to the threshold leaves the current state unchanged.
Missing readings and gaps also leave the state unchanged: they do not establish
that the wind dropped below the threshold. A gust spanning midnight is counted
on its starting day. An above-threshold first reading counts as one gust because
earlier conditions are unknown. Gust state is tracked separately for each station.

For each gust the tool measures elapsed time from the first reading above the
threshold to the first reading below it. A gust starting at 12:00:01.250 and
ending at 12:00:08.500 contributes 00:00:07.250 even if intervening polls are
missing. Long gaps can overestimate the duration if the wind dropped during
the gap. Time is split at UTC midnight, so a full day can show `24:00:00.000`.
An open gust contributes time only up to the station's last recorded poll.
In Excel, use the custom duration format `[h]:mm:ss.000` to show elapsed hours.

At exactly one poll per second, a complete UTC day has 86,400 recorded samples.
The actual total depends on poll interval, scheduling and downtime. Missing wind
values (`None`) do not contribute to wind statistics; an entirely missing day
has blank min/max/average/time-of-maximum fields. A day with no recorded polls
has no row. Timestamps are the logger's recording times. Analysing the active log
includes its currently available readings, so today's row is usually partial.
Older rows containing an additional sensor observation timestamp are supported;
that extra timestamp is ignored in favour of the logger's UTC recording time.

This tool runs on demand; it does not change recording or log rotation.
