"""Resolve GTFS service dates and retain the dates used for trip counting."""

from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from json import dumps, loads
from os import environ
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import duckdb
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from loguru import logger
from pandas.tseries.offsets import Easter

REFERENCE_DATES = "gtfs_reference_dates"
REFERENCE_DATE_REASONS = "gtfs_reference_date_reasons"
NATIONAL_REFERENCE_DATES = "gtfs_national_reference_dates"
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
DAY_TYPES = {"weekday": (1, 2, 3), "saturday": (5,), "sunday": (6,)}
_CACHE_VERSION = 4
_CACHE_METADATA = b"aequitas.gtfs_calendar_cache"


def public_holidays(country: str, year: int) -> set[date]:
    """Holidays excluded when selecting representative GTFS service dates."""
    new_year = date(year, 1, 1)
    christmas = date(year, 12, 25)
    boxing_day = date(year, 12, 26)
    easter = Easter().rollforward(pd.Timestamp(new_year)).date()
    easter_monday = easter + timedelta(days=1)
    days = {new_year, christmas, boxing_day, easter_monday}

    if country == "england":
        # https://www.gov.uk/bank-holidays
        days.add(easter - timedelta(days=2))
        for fixed in sorted(day for day in days if day.weekday() >= 5):
            days.remove(fixed)
            substitute = _monday(fixed)
            while substitute in days:
                substitute += timedelta(days=1)
            days.add(substitute)

        spring = _monday(date(year, 5, 31), before=True)
        early_may = _monday(date(year, 5, 1))
        if year in {1995, 2020}:
            early_may = date(year, 5, 8)
        days.update({early_may, _monday(date(year, 8, 31), before=True)})
        jubilees = {2002: (3, 4), 2012: (4, 5), 2022: (2, 3)}
        if year in jubilees:
            days.update(date(year, 6, day) for day in jubilees[year])
        else:
            days.add(spring)
        one_offs = {1999: (12, 31), 2011: (4, 29), 2022: (9, 19), 2023: (5, 8)}
        if year in one_offs:
            days.add(date(year, *one_offs[year]))

    elif country == "ireland":
        # https://www.workplacerelations.ie/en/what_you_should_know/public-holidays/
        days.update(_monday(date(year, month, 1)) for month in (5, 6, 8))
        days.update({date(year, 3, 17), _monday(date(year, 10, 31), before=True)})
        if year >= 2023:
            february = date(year, 2, 1)
            days.add(february if february.weekday() == 4 else _monday(february))
        if year == 2022:
            days.add(date(year, 3, 18))

    elif country == "netherlands":
        # https://business.gov.nl/regulations/holiday-entitlement/
        royal_day = date(year, 4, 27 if year >= 2014 else 30)
        if royal_day.weekday() == 6:
            royal_day -= timedelta(days=1)
        days.add(royal_day)
        # Liberation Day is widely observed as a day off in lustrum years.
        if year % 5 == 0:
            days.add(date(year, 5, 5))
        days.update(easter + timedelta(days=offset) for offset in (-2, 0, 39, 49, 50))

    elif country == "france":
        # https://www.service-public.gouv.fr/particuliers/vosdroits/F2405
        days.remove(boxing_day)
        days.update(date(year, month, day) for month, day in (
            (5, 1), (5, 8), (7, 14), (8, 15), (11, 1), (11, 11),
        ))
        days.update(easter + timedelta(days=offset) for offset in (39, 50))

    else:
        raise ValueError(f"Unsupported GTFS calendar country: {country}")
    return days


def _monday(day: date, *, before: bool = False) -> date:
    offset = -day.weekday() if before else (-day.weekday()) % 7
    return day + timedelta(days=offset)


def reference_date_overrides(
    feed_name: str, overrides: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Read explicit dates or AEQUITAS_GTFS_REFERENCE_DATES keyed by zip basename."""
    if overrides is None:
        config = loads(environ.get("AEQUITAS_GTFS_REFERENCE_DATES", "{}"))
        if not isinstance(config, dict):
            raise ValueError(
                "AEQUITAS_GTFS_REFERENCE_DATES must be a JSON object keyed by feed name"
            )
        overrides = config.get(feed_name, {})
    if not isinstance(overrides, Mapping):
        raise ValueError(f"GTFS reference dates for {feed_name} must be a mapping")

    normalized = {}
    for day_type, value in overrides.items():
        if day_type not in DAY_TYPES or not isinstance(value, str):
            raise ValueError(f"Invalid GTFS reference date for {feed_name}: {day_type}={value}")
        chosen = date.fromisoformat(value)
        valid_days = (0, 1, 2, 3, 4) if day_type == "weekday" else DAY_TYPES[day_type]
        if chosen.weekday() not in valid_days:
            raise ValueError(f"{value} is not a {day_type} GTFS service date for {feed_name}")
        normalized[day_type] = chosen.isoformat()
    return normalized


def _read_calendars(zf: ZipFile) -> tuple[pd.DataFrame, pd.DataFrame]:
    names = {Path(name).name.lower(): name for name in zf.namelist()}

    def read(name: str, columns: list[str]) -> pd.DataFrame:
        if name in names:
            with zf.open(names[name]) as fh:
                frame = pd.read_csv(fh, dtype=str, keep_default_na=False, usecols=columns)
        else:
            frame = pd.DataFrame(columns=columns)
        return frame

    calendar = read("calendar.txt", ["service_id", "start_date", "end_date", *WEEKDAYS])
    for col in ("start_date", "end_date"):
        calendar[col] = pd.to_datetime(calendar[col], format="%Y%m%d", errors="coerce")
    calendar[list(WEEKDAYS)] = calendar[list(WEEKDAYS)].eq("1")
    calendar = calendar.loc[calendar["start_date"].le(calendar["end_date"])]
    calendar = calendar.set_index("service_id")
    if not calendar.index.is_unique:
        raise ValueError("calendar.txt must contain a single row per service_id")

    exceptions = read("calendar_dates.txt", ["service_id", "date", "exception_type"])
    exceptions["date"] = pd.to_datetime(exceptions["date"], format="%Y%m%d", errors="coerce")
    valid = exceptions["exception_type"].isin(["1", "2"]) & exceptions["date"].notna()
    exceptions = exceptions.loc[valid]
    # Valid GTFS has one exception per service/date. If both arrive, the add wins.
    exceptions = exceptions.sort_values("exception_type").drop_duplicates(["service_id", "date"])
    return calendar, exceptions


def _daily_trip_counts(
    calendar: pd.DataFrame, exceptions: pd.DataFrame, trip_counts: pd.Series,
) -> pd.Series:
    first = min(
        (d for d in (calendar["start_date"].min(), exceptions["date"].min()) if pd.notna(d)),
        default=None,
    )
    if first is None:
        return pd.Series(dtype="int64", index=pd.DatetimeIndex([]))
    last = max(d for d in (calendar["end_date"].max(), exceptions["date"].max()) if pd.notna(d))
    dates = pd.date_range(first, last)
    start = (calendar["start_date"] - first).dt.days.to_numpy()
    end = (calendar["end_date"] - first).dt.days.to_numpy()
    weights = trip_counts.reindex(calendar.index, fill_value=0).to_numpy()

    # Seven weekly prefix sums count trips without expanding calendar rows.
    counts = np.zeros(len(dates), dtype=np.int64)
    for day, col in enumerate(WEEKDAYS):
        weekly = calendar[col].to_numpy()
        offset = (day - first.dayofweek) % 7
        starts = (start[weekly] - offset + 6) // 7
        stops = (end[weekly] - offset) // 7 + 1
        changes = np.zeros(len(counts[offset::7]) + 1, dtype=np.int64)
        np.add.at(changes, starts, weights[weekly])
        np.add.at(changes, stops, -weights[weekly])
        counts[offset::7] = changes[:-1].cumsum()

    exception_dates = (exceptions["date"] - first).dt.days.to_numpy()
    if not exceptions.empty:
        regular = exceptions.join(calendar, on="service_id")
        flags = regular[list(WEEKDAYS)].eq(True).to_numpy()
        scheduled = (
            regular["date"].between(regular["start_date"], regular["end_date"]).to_numpy()
            & flags[np.arange(len(regular)), regular["date"].dt.dayofweek.to_numpy()]
        )
        added = exceptions["exception_type"].eq("1").to_numpy()
        weights = trip_counts.reindex(exceptions["service_id"], fill_value=0).to_numpy()
        np.add.at(counts, exception_dates, (added.astype(int) - scheduled) * weights)
    return pd.Series(counts, index=dates)


def _active_service_ids(
    calendar: pd.DataFrame, exceptions: pd.DataFrame, day: pd.Timestamp,
) -> pd.Index:
    regular = calendar.index[
        calendar[WEEKDAYS[day.dayofweek]]
        & calendar["start_date"].le(day)
        & calendar["end_date"].ge(day)
    ]
    today = exceptions.loc[exceptions["date"].eq(day)]
    removed = today.loc[today["exception_type"].eq("2"), "service_id"]
    added = today.loc[today["exception_type"].eq("1"), "service_id"]
    return regular.difference(removed).union(added)


@dataclass(frozen=True)
class FrequencyWindow:
    start: int
    end: int
    headway: int

    @property
    def departures(self) -> int:
        return (self.end - self.start + self.headway - 1) // self.headway


_CLOCK_PATTERN = r"^\s*(\d+):([0-5]\d):([0-5]\d)\s*$"


def _gtfs_seconds(times: pd.Series) -> pd.Series:
    parts = times.str.extract(_CLOCK_PATTERN).astype(float)
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def read_frequencies(zf: ZipFile) -> dict[str, list[FrequencyWindow]]:
    """Read departure windows for GTFS frequency templates."""
    name = next((n for n in zf.namelist() if Path(n).name.lower() == "frequencies.txt"), None)
    if name is None:
        return {}
    with zf.open(name) as fh:
        rows = pd.read_csv(
            fh, dtype=str, keep_default_na=False,
            usecols=["trip_id", "start_time", "end_time", "headway_secs"],
        )
    rows["start"] = _gtfs_seconds(rows["start_time"])
    rows["end"] = _gtfs_seconds(rows["end_time"])
    rows["headway"] = pd.to_numeric(rows["headway_secs"], errors="coerce")
    valid = rows["end"].gt(rows["start"]) & rows["headway"].gt(0) & rows["headway"].mod(1).eq(0)
    windows: dict[str, list[FrequencyWindow]] = {}
    periods = rows.loc[valid, ["trip_id", "start", "end", "headway"]]
    for trip_id, start, end, headway in periods.itertuples(index=False, name=None):
        windows.setdefault(trip_id, []).append(FrequencyWindow(int(start), int(end), int(headway)))
    return windows


def trip_departure_counts(
    trip_ids: pd.Index, frequencies: Mapping[str, list[FrequencyWindow]],
) -> pd.Series:
    """Count each regular trip once and each frequency template by its departures."""
    expanded = {
        trip: sum(window.departures for window in windows) for trip, windows in frequencies.items()
    }
    return pd.Series(expanded, dtype="int64").reindex(trip_ids, fill_value=1)


@dataclass(frozen=True)
class _TripCalendar:
    service_ids: pd.Series
    calendar: pd.DataFrame
    exceptions: pd.DataFrame
    counts: pd.Series
    eligible: pd.Series


def _load_trip_calendar(
    zf: ZipFile, trips: pd.DataFrame, country: str,
    frequencies: Mapping[str, list[FrequencyWindow]],
) -> _TripCalendar:
    calendar, exceptions = _read_calendars(zf)
    trip_ids = trips[["trip_id", "service_id"]].astype(str).drop_duplicates("trip_id")
    service_ids = trip_ids.set_index("trip_id")["service_id"]
    if frequencies:
        departures = trip_departure_counts(service_ids.index, frequencies)
        trip_counts = departures.groupby(service_ids).sum()
    else:
        trip_counts = service_ids.value_counts()
    counts = _daily_trip_counts(calendar, exceptions, trip_counts)
    holidays = {
        day for year in counts.index.year.unique() for day in public_holidays(country, year)
    }
    eligible = counts.loc[counts.gt(0) & ~counts.index.isin(pd.to_datetime(sorted(holidays)))]
    return _TripCalendar(service_ids, calendar, exceptions, counts, eligible)


def eligible_trip_counts(zf: ZipFile, trips: pd.DataFrame, *, country: str) -> pd.Series:
    """Return positive departure totals on non-holiday dates for national selection."""
    return _load_trip_calendar(zf, trips, country, read_frequencies(zf)).eligible


def choose_national_reference_dates(counts: Iterable[pd.Series]) -> dict[str, str | None]:
    """Maximise active feeds first and departures second, with earliest dates breaking ties."""
    counts = [feed for feed in counts if not feed.empty]
    dates: dict[str, str | None] = dict.fromkeys(DAY_TYPES)
    if not counts:
        return dates
    daily = pd.concat(counts).groupby(level=0).agg(["size", "sum"])
    for day_type, weekdays in DAY_TYPES.items():
        candidates = daily.loc[daily.index.dayofweek.isin(weekdays)]
        if not candidates.empty:
            most_feeds = candidates.loc[candidates["size"].eq(candidates["size"].max())]
            dates[day_type] = most_feeds["sum"].idxmax().date().isoformat()
    return dates


def load_trip_flags(
    zf: ZipFile,
    trips: pd.DataFrame,
    *,
    country: str,
    reference_dates: Mapping[str, str] | None = None,
    national_dates: Mapping[str, str | None] | None = None,
    frequencies: Mapping[str, list[FrequencyWindow]] | None = None,
) -> pd.DataFrame:
    """Return boolean weekday/Saturday/Sunday flags indexed by trip ID.

    Prefer an active national date, then an explicit date. Otherwise select
    the earliest non-holiday date with the most departures of its type.

    A flag is False when the trip does not run on the reference date and also
    when the day type has no reference date. Tell them apart with
    ``unavailable_day_types(flags)`` (``flags.attrs`` records the date or None).
    """
    feed_name = Path(str(zf.filename)).name
    overrides = reference_date_overrides(feed_name, reference_dates)
    schedule = _load_trip_calendar(
        zf, trips, country, read_frequencies(zf) if frequencies is None else frequencies,
    )

    flags = pd.DataFrame(index=schedule.service_ids.index)
    chosen_dates: dict[str, str | None] = {}
    reasons: dict[str, str] = {}
    for day_type, weekdays in DAY_TYPES.items():
        chosen = overrides.get(day_type)
        national = national_dates.get(day_type) if national_dates else None
        if national is not None and pd.Timestamp(national) in schedule.eligible.index:
            chosen = national
        elif chosen is not None:
            if not schedule.counts.get(pd.Timestamp(chosen), 0):
                chosen = None
                reasons[day_type] = "override_date_inactive"
            elif national is not None:
                reasons[day_type] = "national_date_inactive"
        else:
            candidates = schedule.eligible.loc[schedule.eligible.index.dayofweek.isin(weekdays)]
            if candidates.empty:
                reasons[day_type] = "no_active_trips"
            else:
                chosen = candidates.idxmax().date().isoformat()
                if national is not None:
                    reasons[day_type] = "national_date_inactive"
        chosen_dates[day_type] = chosen
        flags[day_type] = (
            schedule.service_ids.isin(
                _active_service_ids(schedule.calendar, schedule.exceptions, pd.Timestamp(chosen)),
            )
            if chosen is not None else False
        )
    flags.attrs[REFERENCE_DATES] = {feed_name: chosen_dates}
    flags.attrs[REFERENCE_DATE_REASONS] = {feed_name: reasons}
    logger.info("GTFS reference dates for {}: {}", feed_name, chosen_dates)
    return flags


def reference_provenance(frame: pd.DataFrame) -> dict[str, object]:
    keys = (REFERENCE_DATES, REFERENCE_DATE_REASONS, NATIONAL_REFERENCE_DATES)
    return {key: frame.attrs[key] for key in keys if key in frame.attrs}


def unavailable_day_types(frame: pd.DataFrame) -> set[str]:
    """Day types with no reference date in any feed, read from frame provenance.

    Flags stay boolean (False = the trip does not run on the reference date). An
    unavailable day type has no reference date at all, so its counts are unknown
    rather than zero. Frames without provenance report nothing unavailable.
    """
    feeds = frame.attrs.get(REFERENCE_DATES)
    if not feeds:
        return set()
    return {
        day_type for day_type in DAY_TYPES
        if all(dates.get(day_type) is None for dates in feeds.values())
    }


def mask_unavailable_service(areas: pd.DataFrame, unavailable: set[str]) -> pd.DataFrame:
    """Null area service columns derived from a day type without a reference date.

    Evening and SQI use weekday trips, so a missing weekday date nulls them too.
    """
    if "weekday" in unavailable:
        for col in ("weekday_trips", "evening_trips"):
            areas[col] = pd.array([pd.NA] * len(areas), dtype="Int64")
        for col in ("no_service", "evening_isolated"):
            areas[col] = pd.array([pd.NA] * len(areas), dtype="boolean")
        areas["sqi"] = np.nan
    if "sunday" in unavailable:
        areas["sunday_trips"] = pd.array([pd.NA] * len(areas), dtype="Int64")
        areas["sunday_desert"] = pd.array([pd.NA] * len(areas), dtype="boolean")
    return areas


def departure_minutes(times: pd.Series) -> pd.Series:
    """Parse GTFS clock times, retaining hours beyond midnight."""
    parts = times.str.extract(r"^\s*(\d+):(\d+)")
    return pd.to_numeric(parts[0], errors="coerce") * 60 + pd.to_numeric(parts[1], errors="coerce")


_STOP_TIME_COLUMNS = {"trip_id", "stop_id", "stop_sequence", "departure_time"}
_DUCKDB_MEMORY_LIMIT = "4GB"

# One placement rule for every path (scheduled trips, frequency templates,
# stop_departure_chunks, England service quality). Per trip, rows are ordered
# by stop_sequence (file order breaks ties) and each untimed stop that lies
# between two timed stops is interpolated linearly by stop position. Untimed
# stops outside those bounds are dropped. Frequency templates shift each
# visit relative to the first timed stop for each window departure. Both paths
# retain fractional seconds until flooring the final departure to minutes.
_STOP_VISITS_VIEW_SQL = f"""
CREATE VIEW stop_visits AS
WITH timed AS (
    SELECT trip_id, stop_id,
           row_number() OVER (PARTITION BY trip_id ORDER BY seq NULLS LAST, row_id) AS pos,
           TRY_CAST(regexp_extract(departure_time, '{_CLOCK_PATTERN}', 1) AS BIGINT) * 3600
           + TRY_CAST(regexp_extract(departure_time, '{_CLOCK_PATTERN}', 2) AS BIGINT) * 60
           + TRY_CAST(regexp_extract(departure_time, '{_CLOCK_PATTERN}', 3) AS BIGINT)
           AS sec
    FROM stop_times
), bounded AS (
    SELECT trip_id, stop_id, pos, sec,
           last_value(sec IGNORE NULLS) OVER earlier AS prev_sec,
           last_value(CASE WHEN sec IS NOT NULL THEN pos END IGNORE NULLS) OVER earlier AS prev_pos,
           first_value(sec IGNORE NULLS) OVER later AS next_sec,
           first_value(CASE WHEN sec IS NOT NULL THEN pos END IGNORE NULLS) OVER later AS next_pos,
           first_value(sec IGNORE NULLS) OVER whole AS anchor_sec
    FROM timed
    WINDOW earlier AS (PARTITION BY trip_id ORDER BY pos
                       ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW),
           later AS (PARTITION BY trip_id ORDER BY pos
                     ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING),
           whole AS (PARTITION BY trip_id ORDER BY pos
                     ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING)
), placed AS (
    SELECT trip_id, stop_id, anchor_sec,
           COALESCE(sec, prev_sec + (next_sec - prev_sec) * (pos - prev_pos)
               / CAST(next_pos - prev_pos AS DOUBLE)
           ) AS dep_sec
    FROM bounded
    WHERE sec IS NOT NULL OR (prev_sec IS NOT NULL AND next_sec IS NOT NULL)
), repeated AS (
    SELECT p.trip_id, p.stop_id, p.dep_sec - p.anchor_sec AS shift,
           w.start + w.headway * unnest(range(w.departures)) AS offset_sec
    FROM placed p JOIN windows w ON w.trip_id = p.trip_id
)
SELECT trip_id, stop_id, CAST(floor(dep_sec / 60.0) AS BIGINT) AS dep_min
FROM placed WHERE trip_id NOT IN (SELECT trip_id FROM windows)
UNION ALL
SELECT trip_id, stop_id, CAST(floor((shift + offset_sec) / 60.0) AS BIGINT) AS dep_min
FROM repeated
"""


def _load_stop_times(
    con: duckdb.DuckDBPyConnection,
    zf: ZipFile,
    name: str,
    trip_ids: pd.Index,
    chunk_size: int,
    max_rows: int | None,
) -> None:
    """Copy the given trips' stop rows into DuckDB, tagged with their file order."""
    con.execute(
        "CREATE TABLE stop_times (row_id BIGINT, trip_id VARCHAR, stop_id VARCHAR, "
        "seq DOUBLE, departure_time VARCHAR)"
    )
    offset = 0
    with zf.open(name) as fh:
        for chunk in pd.read_csv(
            fh, dtype=str, keep_default_na=False, chunksize=chunk_size,
            usecols=lambda col: col in _STOP_TIME_COLUMNS,
        ):
            if max_rows is not None:
                chunk = chunk.iloc[: max(max_rows - offset, 0)]
                if chunk.empty:
                    break
            for column in _STOP_TIME_COLUMNS - set(chunk.columns):
                chunk[column] = ""
            chunk["row_id"] = np.arange(offset, offset + len(chunk))
            offset += len(chunk)
            chunk["seq"] = pd.to_numeric(chunk.pop("stop_sequence"), errors="coerce")
            chunk = chunk.loc[
                chunk["trip_id"].isin(trip_ids),
                ["row_id", "trip_id", "stop_id", "seq", "departure_time"],
            ]
            if not chunk.empty:
                con.register("stop_time_chunk", chunk)
                con.execute("INSERT INTO stop_times SELECT * FROM stop_time_chunk")
                con.unregister("stop_time_chunk")


def _load_windows(
    con: duckdb.DuckDBPyConnection,
    frequencies: Mapping[str, list[FrequencyWindow]],
    template_trips: Iterable[str],
) -> None:
    con.execute(
        "CREATE TABLE windows (trip_id VARCHAR, start BIGINT, headway BIGINT, departures BIGINT)"
    )
    records = [
        (trip, window.start, window.headway, window.departures)
        for trip in template_trips for window in frequencies[trip]
    ]
    if records:
        frame = pd.DataFrame(records, columns=["trip_id", "start", "headway", "departures"])
        con.register("window_rows", frame)
        con.execute("INSERT INTO windows SELECT * FROM window_rows")
        con.unregister("window_rows")


@contextmanager
def stop_visit_store(
    zf: ZipFile,
    stop_times_name: str,
    trip_ids: pd.Index,
    frequencies: Mapping[str, list[FrequencyWindow]],
    template_trips: Iterable[str],
    *,
    chunk_size: int,
    max_rows: int | None = None,
) -> Iterator[duckdb.DuckDBPyConnection]:
    """Yield a spill-to-disk DuckDB whose ``stop_visits`` view lists placed stop visits.

    ``stop_visits(trip_id, stop_id, dep_min)`` holds one row per scheduled stop
    visit and one per window departure of each frequency template, placed by
    the single rule above. Row order and ``chunk_size`` never change the
    result; memory is bounded by the DuckDB limit, the rest spills to disk.
    """
    with TemporaryDirectory(prefix="aequitas_stop_times_") as scratch:
        con = duckdb.connect(str(Path(scratch) / "stop_times.duckdb"))
        try:
            con.execute(f"SET memory_limit = '{_DUCKDB_MEMORY_LIMIT}'")
            con.execute(f"SET temp_directory = '{Path(scratch) / 'spill'}'")
            con.execute("SET preserve_insertion_order = false")
            _load_stop_times(con, zf, stop_times_name, trip_ids, chunk_size, max_rows)
            _load_windows(con, frequencies, template_trips)
            con.execute(_STOP_VISITS_VIEW_SQL)
            yield con
        finally:
            con.close()


def stop_departure_chunks(
    zf: ZipFile,
    stop_times_name: str,
    flags: pd.DataFrame,
    frequencies: Mapping[str, list[FrequencyWindow]],
    *,
    chunk_size: int,
    max_rows: int | None = None,
) -> Iterator[pd.DataFrame]:
    """Stream dated stop departures (trip_id, stop_id, dep_min, flag columns).

    Uses the same per-trip ordered interpolation as England service quality, so
    reach inputs and service counts agree. Untimed stops that cannot be placed
    are absent. Batches hold about ``chunk_size`` rows.
    """
    templates = flags.index[flags.any(axis=1)].intersection(pd.Index(list(frequencies)))
    vectors = max(1, chunk_size // 2048)
    with stop_visit_store(
        zf, stop_times_name, flags.index, frequencies, templates,
        chunk_size=chunk_size, max_rows=max_rows,
    ) as con:
        cursor = con.execute("SELECT trip_id, stop_id, dep_min FROM stop_visits")
        while not (batch := cursor.fetch_df_chunk(vectors_per_chunk=vectors)).empty:
            yield batch.join(flags, on="trip_id", how="inner")


def count_stop_service(
    zf: ZipFile,
    stop_times_name: str,
    flags: pd.DataFrame,
    *,
    evening_start: int,
    max_rows: int | None = None,
    unavailable_as_null: bool = False,
) -> pd.DataFrame:
    """Stream per-stop weekday, weekday evening and Sunday departure counts.

    A day type without a reference date has no counts. By default those columns
    stay 0 (legacy); with ``unavailable_as_null`` they become all-NULL Int64 so
    "no reference date" is distinct from "nothing runs on the reference date".
    """
    totals: dict[str, Counter[str]] = {col: Counter() for col in ("weekday", "evening", "sunday")}
    for chunk in stop_departure_chunks(
        zf, stop_times_name, flags[["weekday", "sunday"]], read_frequencies(zf),
        chunk_size=400_000, max_rows=max_rows,
    ):
        chunk["evening"] = chunk["weekday"] & chunk["dep_min"].ge(evening_start)
        grouped = chunk.groupby("stop_id", sort=False)[list(totals)].sum()
        for col, total in totals.items():
            total.update(grouped[col].to_dict())
    result = pd.DataFrame(totals, dtype="int64").rename_axis("stop_id").reset_index()
    result.attrs.update(flags.attrs)
    if unavailable_as_null:
        missing = unavailable_day_types(result)
        for col in ("weekday", "evening", "sunday"):
            if (col if col != "evening" else "weekday") in missing:
                result[col] = pd.array([pd.NA] * len(result), dtype="Int64")
    return result


def _cache_key(feed: Path, overrides: Mapping[str, str]) -> dict[str, int | str | dict[str, str]]:
    stat = feed.stat()
    return {
        "version": _CACHE_VERSION, "feed": feed.name, "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns, "overrides": dict(overrides),
    }


def read_cached_counts(
    cache: Path, feed: Path, overrides: Mapping[str, str],
) -> pd.DataFrame | None:
    """Reuse only calendar-aware counts from the same feed and date settings."""
    if cache.exists():
        try:
            with pq.ParquetFile(cache) as parquet:
                metadata = parquet.schema_arrow.metadata or {}
                entry = loads(metadata.get(_CACHE_METADATA, b"{}"))
                if not isinstance(entry, dict) or entry.get("key") != _cache_key(feed, overrides):
                    return None
                provenance = entry.get("provenance")
                if not isinstance(provenance, dict):
                    return None
                dates = provenance.get(REFERENCE_DATES)
                if not isinstance(dates, dict) or not isinstance(dates.get(feed.name), dict):
                    return None
                frame = parquet.read().to_pandas()
                frame.attrs.update(provenance)
                return frame
        except (OSError, ValueError) as exc:
            logger.warning("Ignoring unreadable GTFS count cache {}: {}", cache, exc)
    return None


def write_cached_counts(
    frame: pd.DataFrame, cache: Path, feed: Path, overrides: Mapping[str, str],
) -> None:
    """Publish a complete cache atomically after processing the feed."""
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=cache.parent) as directory:
            staged = Path(directory) / cache.name
            table = pa.Table.from_pandas(frame, preserve_index=False)
            metadata = dict(table.schema.metadata or {})
            entry = {"key": _cache_key(feed, overrides), "provenance": reference_provenance(frame)}
            metadata[_CACHE_METADATA] = dumps(entry).encode()
            pq.write_table(table.replace_schema_metadata(metadata), staged)
            staged.replace(cache)
    except (OSError, ValueError) as exc:
        logger.warning("Could not cache GTFS counts at {}: {}", cache, exc)
