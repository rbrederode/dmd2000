"""Summarise weather logs and ZIP archives by station and UTC day.

Run from the repository root::

    python src/ws/analysis.py logs/weather --threshold_wind_gust 10 --output weather_daily.csv

CSV rows 1 and 2 give the four wind settings and their effective values.
Row 3 contains the daily headings, followed by one row per station and UTC day.

Optional --start_date and --end_date use inclusive UTC dates (YYYY-MM-DD).
Without a start date, include the earliest readings; the end defaults to today UTC.

Inputs can be directories or individual files. Readings are sorted by timestamp
using a temporary disk database, including logs with backward clock jumps.
Sample counts include polls with missing wind values. Wind statistics exclude
missing values, and remain blank when there are no valid wind readings.

A gust starts strictly above the threshold and ends strictly below it. Equality
and missing readings leave its state unchanged. A gust crossing midnight is
counted only on its starting day; gaps do not establish that a gust ended.
The first available above-threshold reading counts as a gust start.
time_above_threshold sums elapsed gust time per UTC day (HH:MM:SS.sss).
An open gust is measured through the station's last recorded poll.
time_in_wind_stow estimates the shared Dish Manager wind and missing-data
alarm duration. The same daily total appears on each station row. Weather
logs do not contain precipitation or actual dish movements.
"""

import argparse
import codecs
import csv
import math
import re
import sqlite3
import sys
import tempfile
import zipfile
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Iterable, Iterator


COLUMNS = (
    "date", "weather_station_id", "sample_count", "min_wind_m_s",
    "max_wind_m_s", "avg_wind_m_s", "time_of_max_wind_utc",
    "readings_above_threshold", "time_above_threshold", "time_in_wind_stow", "gust_count",
    "first_reading_datetime_utc", "last_reading_datetime_utc",
)
LOG_NAME = re.compile(r".+\.log(?:\.\d{4}-\d{2}-\d{2}(?:\.zip)?)?$")


@dataclass(frozen=True)
class Reading:
    timestamp: datetime
    station_id: str
    wind: float | None


def parse_readings(stream: Iterable[str], source: str, skip_invalid_lines: bool = False) -> Iterator[Reading]:
    """Parse current logs and older rows with a trailing observation timestamp."""
    previous = None
    clock_jumps = 0
    for line_number, line in enumerate(stream, 1):
        unpadded = line.lstrip("\x00")
        if unpadded != line:
            print(f"Warning: {source}:{line_number}: removed {len(line) - len(unpadded)} "
                  "leading NUL padding bytes; no readings recovered from the padding.", file=sys.stderr)
            line = unpadded
        if not line.strip():
            continue
        try:
            fields = [field.strip() for field in line.split("|")]
            if len(fields) not in (8, 9) or not fields[1]:
                raise ValueError("expected timestamp, station, health and five measurements")
            timestamp = datetime.strptime(fields[0], "%Y-%m-%d %H:%M:%S,%f UTC").replace(
                tzinfo=timezone.utc
            )
            wind = None if fields[3] == "None" else float(fields[3])
            if wind is not None and (not math.isfinite(wind) or wind < 0):
                raise ValueError("wind must be finite and non-negative, or None")
            if previous is not None and timestamp < previous:
                clock_jumps += 1
        except ValueError as exc:
            if skip_invalid_lines:
                print(f"Warning: {source}:{line_number}: skipped invalid reading: {exc}", file=sys.stderr)
                continue
            raise ValueError(f"{source}:{line_number}: {exc}") from exc
        previous = timestamp
        yield Reading(timestamp, fields[1], wind)
    if clock_jumps:
        print(f"Warning: {source}: {clock_jumps} backward timestamp jump(s); "
              "readings will be sorted by recorded UTC time.", file=sys.stderr)


def discover_logs(inputs: Iterable[Path]) -> list[Path]:
    """Find weather logs; resolve repeated input paths once."""
    paths = set()
    for supplied in inputs:
        supplied = supplied.expanduser()
        if supplied.is_dir():
            paths.update(path.resolve() for path in supplied.iterdir()
                         if path.is_file() and not path.name.startswith(".")
                         and LOG_NAME.fullmatch(path.name))
        elif supplied.is_file():
            paths.add(supplied.resolve())
        else:
            raise ValueError(f"input does not exist: {supplied}")
    if not paths:
        raise ValueError("no weather logs found")
    return sorted(paths)


def decode_lines(stream: BinaryIO, source: str, encoding: str) -> Iterator[str]:
    """Decode strictly, reporting the exact input and line on failure."""
    for line_number, raw in enumerate(stream, 1):
        try:
            yield raw.decode(encoding)
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"{source}:{line_number}: cannot decode using {encoding}: {exc}. "
                "Use --encoding with the log's encoding (e.g. latin-1 for older "
                "single-byte logs)."
            ) from exc


def read_logs(paths: Iterable[Path], encoding: str = "utf-8",
              skip_invalid_lines: bool = False) -> Iterator[Reading]:
    """Sort on disk, keeping RAM bounded and opening one input at a time."""
    with tempfile.TemporaryDirectory(prefix="weather-analysis-") as directory:
        connection = sqlite3.connect(str(Path(directory) / "readings.sqlite"))
        try:
            connection.execute("PRAGMA temp_store=FILE")
            connection.execute("CREATE TABLE readings (timestamp TEXT, station_id TEXT, wind REAL)")

            def load(stream: BinaryIO, source: str) -> None:
                connection.executemany(
                    "INSERT INTO readings VALUES (?, ?, ?)",
                    ((r.timestamp.isoformat(timespec="microseconds"), r.station_id, r.wind)
                     for r in parse_readings(decode_lines(stream, source, encoding), source, skip_invalid_lines)),
                )

            for path in paths:
                if path.suffix == ".zip":
                    try:
                        with zipfile.ZipFile(path) as archive:
                            for member in archive.infolist():
                                parts = PurePosixPath(member.filename).parts
                                if member.is_dir() or any(part.startswith(".") or part == "__MACOSX" for part in parts):
                                    continue
                                with archive.open(member) as stream:
                                    load(stream, f"{path}!{member.filename}")
                    except zipfile.BadZipFile as exc:
                        raise ValueError(f"{path}: {exc}") from exc
                else:
                    with path.open("rb") as stream:
                        load(stream, str(path))
            connection.commit()
            # Exact overlapping timestamp/station/wind records count once.
            for timestamp, station_id, wind in connection.execute(
                "SELECT DISTINCT timestamp, station_id, wind FROM readings "
                "ORDER BY timestamp, station_id, wind"
            ):
                yield Reading(datetime.fromisoformat(timestamp), station_id, wind)
        finally:
            connection.close()


def format_duration(value: timedelta) -> str:
    """Format elapsed time without wrapping a full day to 00:00:00."""
    milliseconds = value // timedelta(milliseconds=1)
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{seconds:02}.{millis:03}"


class WindStow:
    """Replay the pooled WeatherStationList alarm between log events.

    Both arrivals and expirations can change the mean. Evaluate each interval
    using its remaining readings, even if no new sample arrived during it.
    """
    def __init__(self, threshold_wind_gust: float, threshold_wind_avg: float,
                 threshold_wind_count: int, rolling_window: int):
        for name, value in (("threshold_wind_gust", threshold_wind_gust),
                            ("threshold_wind_avg", threshold_wind_avg)):
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and non-negative")
        if type(threshold_wind_count) is not int or threshold_wind_count < 0:
            raise ValueError("threshold_wind_count must be a non-negative integer")
        if type(rolling_window) is not int or not 0 < rolling_window <= timedelta.max.days * 86400:
            raise ValueError("rolling_window must be a positive number of seconds")
        self.window = timedelta(seconds=rolling_window)
        self.threshold_wind_gust = threshold_wind_gust
        self.threshold_wind_avg = threshold_wind_avg
        self.threshold_wind_count = threshold_wind_count
        self.samples = deque()
        self.gust_count = 0
        self.last = None
        self.totals = defaultdict(timedelta)

    def _active(self) -> bool:
        # After the first poll, an empty window means the data timeout elapsed.
        if not self.samples or self.gust_count > self.threshold_wind_count:
            return True
        winds = [r.wind for r in self.samples if r.wind is not None]
        return bool(winds) and sum(winds) / len(winds) > self.threshold_wind_avg

    def _advance(self, end: datetime) -> None:
        start = self.last
        self.last = end
        if start is None or start == end or not self._active():
            return
        while start.date() < end.date():
            midnight = start.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            self.totals[start.date()] += midnight - start
            start = midnight
        self.totals[start.date()] += end - start

    def add(self, reading: Reading) -> None:
        now = reading.timestamp
        # A reading at the cutoff contributes up to its expiry instant.
        # Removing it before the next interval adds no time at the boundary.
        while self.samples and now - self.samples[0].timestamp >= self.window:
            expired = self.samples[0]
            self._advance(expired.timestamp + self.window)
            self.samples.popleft()
            if expired.wind is not None and expired.wind > self.threshold_wind_gust:
                self.gust_count -= 1
        self._advance(now)
        self.samples.append(reading)
        if reading.wind is not None and reading.wind > self.threshold_wind_gust:
            self.gust_count += 1


@dataclass
class DailySummary:
    day: date
    station_id: str
    first: datetime
    last: datetime
    sample_count: int = 0
    valid_count: int = 0
    minimum: float | None = None
    maximum: float | None = None
    mean: float = 0.0
    maximum_time: datetime | None = None
    above_count: int = 0
    gust_count: int = 0
    time_above_threshold: timedelta = timedelta()
    time_in_wind_stow: timedelta = timedelta()

    def add(self, reading: Reading, threshold: float, gust_started: bool) -> None:
        self.sample_count += 1
        self.last = reading.timestamp
        if reading.wind is None:
            return
        wind = reading.wind
        self.valid_count += 1
        self.mean += (wind - self.mean) / self.valid_count
        self.minimum = wind if self.minimum is None else min(self.minimum, wind)
        if self.maximum is None or wind > self.maximum:
            self.maximum = wind
            self.maximum_time = reading.timestamp
        self.above_count += int(wind > threshold)
        self.gust_count += int(gust_started)

    def row(self) -> list:
        def number(value):
            return "" if value is None else f"{value:.6f}"

        return [
            self.day.isoformat(), self.station_id, self.sample_count,
            number(self.minimum), number(self.maximum),
            number(self.mean if self.valid_count else None),
            self.maximum_time.time().isoformat(timespec="milliseconds") if self.maximum_time else "",
            self.above_count, format_duration(self.time_above_threshold),
            format_duration(self.time_in_wind_stow), self.gust_count,
            self.first.isoformat(timespec="milliseconds"),
            self.last.isoformat(timespec="milliseconds"),
        ]


def daily_summaries(readings: Iterable[Reading], threshold_wind_gust: float,
                    threshold_wind_avg: float = 10.0, threshold_wind_count: int = 3,
                    rolling_window: int = 30) -> Iterator[DailySummary]:
    """Aggregate sorted readings by station and replay one shared DM alarm."""
    stow = WindStow(threshold_wind_gust, threshold_wind_avg, threshold_wind_count, rolling_window)
    summaries = []
    latest = {}
    gust_start = {}
    for reading in readings:
        stow.add(reading)
        station = reading.station_id
        now = reading.timestamp
        day = now.date()
        summary = latest.get(station)
        if summary is None or summary.day != day:
            # Wait for this station's next poll before extending through midnight.
            # A different station reporting tomorrow cannot extend this one's log.
            if station in gust_start:
                start = gust_start[station]
                midnight = start.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
                summary.time_above_threshold += midnight - start
                gust_start[station] = now.replace(hour=0, minute=0, second=0, microsecond=0)
            summary = latest[station] = DailySummary(day, station, now, now)
            summaries.append(summary)

        started = reading.wind is not None and reading.wind > threshold_wind_gust and station not in gust_start
        if started:
            gust_start[station] = now
        elif reading.wind is not None and reading.wind < threshold_wind_gust and station in gust_start:
            summary.time_above_threshold += now - gust_start.pop(station)
        summary.add(reading, threshold_wind_gust, started)

    for station, start in gust_start.items():
        summary = latest[station]
        summary.time_above_threshold += summary.last - start
    for summary in sorted(summaries, key=lambda row: (row.day, row.station_id)):
        summary.time_in_wind_stow = stow.totals[summary.day]
        yield summary


def parse_date(value: str) -> date:
    """Require the unambiguous calendar-date format used in the summary CSV."""
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid date {value!r}; expected YYYY-MM-DD") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("inputs", nargs="+", type=Path, help="weather log directories, plain logs or ZIP archives")
    parser.add_argument("--threshold_wind_gust", "--threshold", required=True, type=float,
                        help="gust speed threshold in m/s (strictly exceeded)")
    parser.add_argument("--threshold_wind_avg", type=float, default=10.0,
                        help="mean wind threshold in m/s (default: 10)")
    parser.add_argument("--threshold_wind_count", type=int, default=3,
                        help="gust sample count to exceed (default: 3, alarms on the fourth)")
    parser.add_argument("--rolling_window", type=int, default=30,
                        help="alarm window and missing-data timeout in seconds (DM threshold_timeout, default: 30)")
    parser.add_argument("--output", type=Path, default=Path("weather_daily.csv"), help="summary CSV (default: weather_daily.csv)")
    parser.add_argument("--encoding", default="utf-8", help="input log encoding, e.g. latin-1 (default: utf-8); CSV output is UTF-8")
    parser.add_argument("--skip-invalid-lines", action="store_true", help="warn and skip malformed readings; default is to stop (decoding errors still stop)")
    parser.add_argument("--start_date", "--start-date", type=parse_date, metavar="YYYY-MM-DD",
                        help="first UTC date to include (default: earliest available date)")
    parser.add_argument("--end_date", "--end-date", type=parse_date, metavar="YYYY-MM-DD",
                        default=datetime.now(timezone.utc).date(),
                        help="last UTC date to include (default: today UTC)")
    args = parser.parse_args(argv)
    if args.start_date is not None and args.start_date > args.end_date:
        parser.error("start_date must be on or before end_date (which defaults to today UTC)")
    # Finish writing a temporary file before replacing an existing summary.
    import os

    temporary = None
    try:
        try:
            codecs.lookup(args.encoding)
        except LookupError as exc:
            raise ValueError(f"unknown input encoding: {args.encoding}") from exc
        paths = discover_logs(args.inputs)
        output = args.output.expanduser().resolve()
        if output in paths:
            raise ValueError("output must not overwrite an input log")
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=output.parent,
                                         prefix=".weather-summary-", suffix=".csv", delete=False) as stream:
            temporary = Path(stream.name)
            writer = csv.writer(stream)
            settings = {
                "threshold_wind_gust": args.threshold_wind_gust,
                "threshold_wind_avg": args.threshold_wind_avg,
                "threshold_wind_count": args.threshold_wind_count,
                "rolling_window": args.rolling_window,
            }
            writer.writerow(settings.keys())
            writer.writerow(settings.values())
            writer.writerow(COLUMNS)
            count = 0
            readings = read_logs(paths, args.encoding, args.skip_invalid_lines)
            for summary in daily_summaries(readings, **settings):
                # Filter summaries so earlier readings still establish whether a
                # gust crossing the start boundary began on a preceding day.
                if args.start_date is not None and summary.day < args.start_date:
                    continue
                if summary.day > args.end_date:
                    break
                writer.writerow(summary.row())
                count += 1
        os.replace(temporary, output)
        print(f"Wrote {count} daily summary rows to {output}")
        return 0
    except (OSError, ValueError, zipfile.BadZipFile, EOFError, sqlite3.Error) as exc:
        print(f"Weather analysis failed: {exc}", file=sys.stderr)
        return 1
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
