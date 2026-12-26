"""Download all hourly Meteostat observations for an inclusive UTC date range."""

import argparse
from datetime import date, datetime, time
from pathlib import Path
import sys

# Direct execution puts this file ahead of the third-party meteostat package.
if __name__ == "__main__" and sys.path and Path(sys.path[0]).resolve() == Path(__file__).resolve().parent:
    sys.path.pop(0)


def download(station_id: str, start_date: date, end_date: date, output: Path) -> None:
    """Write one row per UTC hour with blank fields for missing readings."""
    import meteostat as ms
    import pandas as pd

    start = datetime.combine(start_date, time.min)
    end = datetime.combine(end_date, time(23))
    data = ms.hourly(ms.Station(id=station_id), start, end, model=False).fetch()
    if data is None or data.dropna(how="all").empty:
        raise RuntimeError(f"No hourly observations returned for {station_id} from {start_date} to {end_date}")

    hours = pd.date_range(start, end, freq="h", name="datetime_utc")
    result = data.reindex(hours)
    missing = result.isna().all(axis=1).sum()
    result.insert(0, "station_id", station_id)
    for field, label in (("wspd", "wind_speed_m_s"), ("wpgt", "wind_gust_m_s")):
        if field in result:
            result[label] = (result[field] / 3.6).round(3)

    result.to_csv(output, date_format="%Y-%m-%dT%H:%M:%SZ")
    print(f"{output}: {len(hours)} hourly rows, {missing} hours without observations.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--station-id", "--station_id", required=True, help="Meteostat station ID, e.g. 03318")
    parser.add_argument("--start-date", "--start_date", required=True, type=date.fromisoformat, metavar="YYYY-MM-DD")
    parser.add_argument("--end-date", "--end_date", required=True, type=date.fromisoformat, metavar="YYYY-MM-DD")
    parser.add_argument("-o", "--output", type=Path, help="CSV path (default includes station ID and dates)")
    args = parser.parse_args()
    if not args.station_id.isascii() or not args.station_id.isalnum():
        parser.error("Station ID must contain only letters and digits")
    if args.end_date < args.start_date:
        parser.error("End date must be on or after start date")

    output = args.output or Path(f"meteostat_{args.station_id}_{args.start_date}_{args.end_date}.csv")
    try:
        download(args.station_id, args.start_date, args.end_date, output)
    except (RuntimeError, OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
