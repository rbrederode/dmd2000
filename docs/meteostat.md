# Download hourly weather observations

`src/sdk/util/meteostat.py` exports a single Meteostat station's hourly observations
to CSV. Both dates are inclusive in UTC. Use the same date twice for a single day.

## Setup

Run the commands from the repository root. Skip setup if the dedicated
Meteostat environment already exists. Keeping it separate avoids changing
the DMD applications' dependencies.

```bash
python3.12 -m venv .venv/meteostat
.venv/meteostat/bin/python -m pip install meteostat==2.4.1
```

## Example

Find the Meteostat ID on the station's page. For example,
[Blackpool Airport](https://meteostat.net/en/station/03318) is station
`03318`, about 29 km from Longridge, Lancashire. Keep the leading zero.

```bash
.venv/meteostat/bin/python src/sdk/util/meteostat.py \
    --station-id 03318 \
    --start-date 2026-10-22 \
    --end-date 2026-12-22
```

This writes `meteostat_03318_2026-10-22_2026-12-22.csv` in the current
directory, with 1,488 hourly rows from 00:00 UTC on 22 October through
23:00 UTC on 22 December. UTC days always contain 24 rows, including on
local daylight saving changeover dates.

| Option | Meaning |
| --- | --- |
| `--station-id` | Required Meteostat station identifier |
| `--start-date` | Required first UTC date, YYYY-MM-DD |
| `--end-date` | Required last UTC date, YYYY-MM-DD |
| `-o`, `--output` | Optional CSV path, for example `-o weather.csv`. The parent directory must exist. A successful export replaces the file. |
| `-h`, `--help` | Show command help |

The three required options also accept underscores, for example `--station_id`.

## Reading the CSV

The utility requests all fields from Meteostat's standard hourly observation
providers with model data disabled. Blank cells mean missing readings. The
reported count of missing hours includes only hours with no measurements at
all. Individual fields may have more gaps. If no observations are returned
for the entire period, the command exits with an error before writing the CSV.

| Column | Meaning |
| --- | --- |
| `datetime_utc` | UTC timestamp, for example `2026-10-22T00:00:00Z` |
| `station_id` | Meteostat ID. Import as text in Excel to keep leading zeros. |
| `temp` | Air temperature (°C) |
| `rhum` | Relative humidity (%) |
| `prcp` | Hourly precipitation (mm) |
| `snwd` | Snow depth (cm) |
| `wdir` | Wind direction (degrees) |
| `wspd`, `wpgt` | Wind speed and peak gust (km/h) |
| `pres` | Mean sea level pressure (hPa) |
| `tsun` | Sunshine duration (minutes) |
| `cldc` | Cloud cover (oktas) |
| `coco` | Weather condition code |
| `wind_speed_m_s`, `wind_gust_m_s` | Wind speed and peak gust divided by 3.6, rounded to three decimal places (m/s) |

See [Meteostat's parameter reference](https://meteostat.net/docs/parameters)
for the source fields. Hourly summaries cannot reconstruct the timing or
number of individual gusts used by the [wind stow rules](wind_stow.md).
