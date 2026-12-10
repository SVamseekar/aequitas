"""Conservative GTFS repairs shared by France's schedule index, events and clips."""

from __future__ import annotations

import csv
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from io import BytesIO, TextIOWrapper
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit
from zipfile import ZipFile, ZipInfo
from zoneinfo import available_timezones

import pandas as pd

from aequitas.core.gtfs_calendar import WEEKDAYS
from aequitas.core.gtfs_tables import FeedTables, feed_tables
from aequitas.france.constants import (
    CARPOOL_AGENCY_PATTERN,
    CARPOOL_REASON,
    CARPOOL_ROUTE_DESC_PATTERN,
    CARPOOL_ROUTE_TYPE,
)

type Audit = dict[str, dict[str, int | str | list[str] | list[list[str]]]]

OPTIONAL_AGENCY_FIELDS = {
    "agency_id",
    "agency_lang",
    "agency_phone",
    "agency_fare_url",
    "agency_email",
}
BARE_AGENCY_HOST = re.compile(
    r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+"
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\.?(?::[0-9]+)?(?:[/?#]\S*)?"
)
STOP_TIME_SERVICE_FIELDS = {
    "trip_id", "stop_sequence", "stop_id", "location_group_id", "location_id",
    "arrival_time", "departure_time", "pickup_type", "drop_off_type",
    "continuous_pickup", "continuous_drop_off", "start_pickup_drop_off_window",
    "end_pickup_drop_off_window", "pickup_booking_rule_id", "drop_off_booking_rule_id",
}
FLEX_WINDOW_FIELDS = {"start_pickup_drop_off_window", "end_pickup_drop_off_window"}


def carpool_routes(routes: pd.DataFrame, agency: pd.DataFrame) -> pd.Series:
    """Evidence field (``route_desc`` or ``agency_name``) per carpool route, indexed as ``routes``.

    Non-carpool routes are absent. Route and stop names are never evidence (see constants).
    """
    blank = pd.Series("", index=routes.index, dtype=str)
    desc = routes.get("route_desc", blank).fillna("")
    names = blank
    if "agency_name" in agency and not agency.empty:
        if len(agency) == 1:
            names = pd.Series(str(agency["agency_name"].iloc[0]), index=routes.index)
        elif "agency_id" in agency and "agency_id" in routes:
            lookup = agency.drop_duplicates("agency_id").set_index("agency_id")["agency_name"]
            names = routes["agency_id"].map(lookup).fillna("")
    by_desc = desc.str.contains(CARPOOL_ROUTE_DESC_PATTERN, case=False, regex=True)
    by_agency = names.astype(str).str.contains(CARPOOL_AGENCY_PATTERN, case=False, regex=True)
    evidence = pd.Series(pd.NA, index=routes.index, dtype="string")
    evidence[by_agency] = "agency_name"
    evidence[by_desc] = "route_desc"
    return evidence.dropna().astype(str)


@contextmanager
def scheduled_stop_times(feed: ScheduleFeed) -> Iterator[FeedTables]:
    """Expose scheduled rows to the shared stop-time loader and retain Flex windows for coverage."""
    member = feed.members["stop_times.txt"]
    columns = feed.stop_time_columns()
    with feed_tables(feed) as store:
        if FLEX_WINDOW_FIELDS & columns and "flex_windows" not in store.loaded:
            store.stop_times(feed, member)
            fields = {
                "trip_id", "stop_id", "location_group_id", "location_id", "pickup_type",
                *FLEX_WINDOW_FIELDS,
            }
            projection = ", ".join(
                f"coalesce({col}, '') AS {col}" if col in columns else f"'' AS {col}"
                for col in sorted(fields)
            )
            has_window = " OR ".join(f"trim({col}) <> ''" for col in sorted(FLEX_WINDOW_FIELDS))
            # Use the same source row ordinal as the shared loader, even when stop sequences repeat.
            with store.csv_rows(feed, member):
                store.db.execute(f"""
                    CREATE TEMP TABLE flex_windows AS
                    SELECT * FROM (
                        SELECT row_number() OVER () - 1 AS row_id, {projection} FROM csv_rows
                    ) WHERE {has_window}
                """)
            # Keep sequence positions for neighboring fixed calls. A window provides neither
            # a stop ID for departures nor a scheduled clock to anchor interpolation.
            store.db.execute("""
                UPDATE stop_times SET stop_id = '', sec = NULL FROM flex_windows
                WHERE stop_times.row_id = flex_windows.row_id
            """)
            store.loaded.add("flex_windows")
        yield store


def _valid_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        return (
            url.scheme in {"http", "https"}
            and bool(url.hostname)
            and not any(char.isspace() for char in value)
        )
    except ValueError:
        return False


def catalogue_agency_url(entry: Mapping[str, object]) -> tuple[str, str] | None:
    """Use the resource's explicit NAP page, or its download URL if absent."""
    for field in ("page_url", "url"):
        value = entry.get(field)
        if not isinstance(value, str) or not _valid_url(value):
            continue
        if field == "url" or urlsplit(value).hostname == "transport.data.gouv.fr":
            return f"nap_gtfs_catalog.json:{field}", value
    return None


def _repair_agency_urls(
    agency: pd.DataFrame,
    audit: Audit,
    fallback: tuple[str, str] | None,
) -> None:
    name = "agency.txt"
    values = agency.get("agency_url", pd.Series("", index=agency.index, dtype=str))
    stripped = values.str.strip()
    bare = stripped.str.fullmatch(BARE_AGENCY_HOST)
    if bare.any():
        replacements = {value: "https://" + value.strip() for value in values[bare].unique()}
        values = values.replace(replacements)
        agency["agency_url"] = values
        audit["prefix_agency_url_https"] = {
            name: int(bare.sum()),
            "source": "agency.txt:agency_url",
            "values": [list(pair) for pair in sorted(replacements.items())],
        }

    missing = stripped.eq("")
    if fallback is None or not missing.any():
        return
    source, value = fallback
    agency["agency_url"] = values.mask(missing, value)
    audit["fill_agency_url"] = {name: int(missing.sum()), "source": source, "value": value}


class ScheduleFeed(ZipFile):
    """Overlay small repaired tables on the source archive without rewriting large members."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.members = {
            Path(name).name.lower(): name
            for name in self.namelist()
            if not name.startswith("__MACOSX/")
        }
        self._repaired: dict[str, pd.DataFrame] = {}
        self.quarantined_trips: set[str] = set()
        self.quarantined_trip_rows = pd.DataFrame(columns=["trip_id", "route_id", "service_id"])
        self.quarantined_services: set[str] = set()

    def open(
        self,
        name: str | ZipInfo,
        mode: str = "r",
        pwd: bytes | None = None,
        *,
        force_zip64: bool = False,
    ) -> BinaryIO:
        if mode == "r" and isinstance(name, str) and name in self._repaired:
            return BytesIO(self._repaired[name].to_csv(index=False).encode("utf-8"))
        return super().open(name, mode, pwd, force_zip64=force_zip64)

    def table(self, name: str) -> pd.DataFrame:
        member = self.members[name]
        if member in self._repaired:
            return self._repaired[member]
        with self.open(member) as stream:
            return pd.read_csv(stream, dtype=str, keep_default_na=False)

    def stop_time_columns(self) -> set[str]:
        with self.open(self.members["stop_times.txt"]) as stream:
            return set(pd.read_csv(stream, nrows=0, dtype=str, keep_default_na=False).columns)

    def _repair_agency(self, audit: Audit, fallback: tuple[str, str] | None) -> None:
        name = "agency.txt"
        if name not in self.members:
            return
        rows = []
        surplus = empty_surplus = padded = 0
        with self.open(self.members[name]) as stream:
            reader = csv.reader(TextIOWrapper(stream, encoding="utf-8-sig"))
            columns = next(reader, [])
            if not columns:
                raise ValueError("agency.txt has no header")
            for row in reader:
                if not row:
                    continue
                if len(row) > len(columns):
                    if any(value.strip() for value in row[len(columns) :]):
                        surplus += 1
                    else:
                        empty_surplus += 1
                    row = row[: len(columns)]
                elif len(row) < len(columns):
                    padded += 1
                    row.extend([""] * (len(columns) - len(row)))
                rows.append(row)
        agency = pd.DataFrame(rows, columns=columns, dtype=str)
        if not agency.columns.is_unique:
            raise ValueError("agency.txt has duplicate columns")
        if surplus:
            audit["surplus_agency_fields"] = {name: surplus}
        if empty_surplus:
            audit["surplus_empty_fields"] = {name: empty_surplus}
        if padded:
            audit["short_agency_rows"] = {name: padded}
        optional = agency.loc[:, agency.columns.isin(OPTIONAL_AGENCY_FIELDS)]
        blank = optional.apply(lambda column: column.str.fullmatch(r"\s+"))
        normalized = int(blank.any(axis=1).sum())
        if normalized:
            agency[optional.columns] = optional.mask(blank, "")
            audit["blank_optional_metadata"] = {name: normalized}
        _repair_agency_urls(agency, audit, fallback)
        if "agency_timezone" in agency:
            values = agency["agency_timezone"]
            missing = values.str.strip().eq("")
            peers = values.loc[~missing].unique()
            if missing.any() and len(peers) == 1 and peers[0] in available_timezones():
                agency.loc[missing, "agency_timezone"] = peers[0]
                audit["fill_agency_timezone"] = {name: int(missing.sum())}
        self._repaired[self.members[name]] = agency

    def _repair_base_calendar(self, rows: pd.DataFrame, audit: Audit) -> pd.DataFrame:
        name = "calendar.txt"
        start_date, end_date = rows["start_date"], rows["end_date"]
        start = pd.to_datetime(start_date, format="%Y%m%d", errors="coerce")
        end = pd.to_datetime(end_date, format="%Y%m%d", errors="coerce")
        # Use R5's supported bounds. Explicit additions can still supply invalid rules.
        valid = (
            start_date.str.fullmatch(r"\d{8}")
            & end_date.str.fullmatch(r"\d{8}")
            & start.ge("1850-01-01")
            & end.le("2200-12-31")
            & start.le(end)
        )
        usable = rows.loc[valid].copy()
        if not valid.all():
            ids = set(rows.loc[~valid, "service_id"])
            self.quarantined_services.update(ids - set(usable.service_id))
            audit["invalid_base_calendar_dates"] = {
                name: int((~valid).sum()),
                "service_ids": sorted(ids),
            }

        disputed_keys = []
        dropped = []
        conflicting_rows = equivalent_rows = 0
        weekdays = list(WEEKDAYS)
        repeated = usable.loc[usable.service_id.duplicated(keep=False)]
        for service_id, group in repeated.groupby("service_id", sort=True):
            active_dates = []
            for idx, row in group.iterrows():
                dates = pd.date_range(start.loc[idx], end.loc[idx])
                enabled = [day for day, column in enumerate(weekdays) if row[column] == "1"]
                active_dates.append(set(dates[dates.dayofweek.isin(enabled)]))
            common = set.intersection(*active_dates)
            disputed = set.union(*active_dates) - common
            dropped.extend(group.index[1:])
            if not disputed:
                equivalent_rows += len(group) - 1
                continue

            conflicting_rows += len(group)
            disputed_keys.extend([service_id, day.strftime("%Y%m%d")] for day in sorted(disputed))
            if not common:
                dropped.append(group.index[0])
                self.quarantined_services.add(service_id)
                continue
            # The intersection of weekly rules is their overlapping range
            # with only weekdays enabled by every source row.
            first = group.index[0]
            usable.loc[first, "start_date"] = group.start_date.max()
            usable.loc[first, "end_date"] = group.end_date.min()
            usable.loc[first, weekdays] = group[weekdays].eq("1").all().map({True: "1", False: "0"})
        if disputed_keys:
            audit["conflicting_calendar"] = {
                name: conflicting_rows,
                "service_ids": sorted({key[0] for key in disputed_keys}),
                "keys": disputed_keys,
            }
        if equivalent_rows:
            audit.setdefault("equivalent_calendar_rows", {})[name] = equivalent_rows
        return usable.drop(index=dropped)

    def _repair_calendar_dates(self, rows: pd.DataFrame, audit: Audit) -> pd.DataFrame:
        name = "calendar_dates.txt"
        keys = ["service_id", "date"]
        repeated = rows.loc[rows.duplicated(keys, keep=False)]
        disputed_keys = []
        dropped = []
        conflicting_rows = equivalent_rows = 0
        for key, group in repeated.groupby(keys, sort=True):
            valid = group.loc[group.exception_type.isin(["1", "2"])]
            first = valid.index[0] if not valid.empty else group.index[0]
            dropped.extend(group.index.difference([first]))
            if valid.exception_type.nunique() == 2:
                # Suppress base-calendar service only on ambiguous dates.
                rows.loc[first, "exception_type"] = "2"
                disputed_keys.append(list(key))
                conflicting_rows += len(group)
            else:
                equivalent_rows += len(group) - 1
        if disputed_keys:
            audit["conflicting_calendar_dates"] = {name: conflicting_rows, "keys": disputed_keys}
        if equivalent_rows:
            audit.setdefault("equivalent_calendar_rows", {})[name] = equivalent_rows
        return rows.drop(index=dropped)

    def _repair_calendars(self, audit: Audit) -> None:
        repeated: dict[str, int | str | list[str] | list[list[str]]] = {}
        for name, repair in (
            ("calendar.txt", self._repair_base_calendar),
            ("calendar_dates.txt", self._repair_calendar_dates),
        ):
            if name not in self.members:
                continue
            rows = self.table(name)
            unique = rows.drop_duplicates().copy()
            if len(unique) < len(rows):
                repeated[name] = len(rows) - len(unique)
            unique = repair(unique, audit)
            if len(rows) != len(unique):
                self._repaired[self.members[name]] = unique
        if repeated:
            audit["identical_calendar_rows"] = repeated

    def _reclassify_carpool(self, audit: Audit) -> None:
        """Give carpool routes ``CARPOOL_ROUTE_TYPE`` so no France mode counts them (FR-07b)."""
        name = "routes.txt"
        if name not in self.members:
            return
        routes = self.table(name)
        if not {"route_id", "route_type"} <= set(routes.columns):
            return
        agency = self.table("agency.txt") if "agency.txt" in self.members else pd.DataFrame()
        evidence = carpool_routes(routes, agency)
        if evidence.empty:
            return
        routes = routes.copy()
        published = routes.loc[evidence.index, "route_type"]
        routes.loc[evidence.index, "route_type"] = str(CARPOOL_ROUTE_TYPE)
        self._repaired[self.members[name]] = routes
        audit["carpool_routes"] = {
            name: len(evidence),
            "reason": CARPOOL_REASON,
            "routes": [
                [str(route_id), str(route_type), field]
                for route_id, route_type, field in zip(
                    routes.loc[evidence.index, "route_id"], published, evidence, strict=True,
                )
            ],
        }

    def repair(
        self,
        audit: Audit | None = None,
        *,
        agency_url: tuple[str, str] | None = None,
    ) -> None:
        """Prepare a consistent read view and optionally count each affected source row."""
        report: Audit = audit if audit is not None else {}
        self._repair_agency(report, agency_url)
        self._reclassify_carpool(report)
        self._repair_calendars(report)

        trips_name = "trips.txt"
        trips = self.table(trips_name)
        duplicates = trips.loc[trips.duplicated("trip_id", keep=False)]
        trip_keys = ["trip_id", "route_id", "service_id"]
        services = duplicates[trip_keys].drop_duplicates()
        duplicate_ids = set(services.trip_id)
        conflict_ids = set(services.loc[services.trip_id.duplicated(), "trip_id"])
        check_times = duplicate_ids - conflict_ids

        stops = self.table("stops.txt")
        candidates: set[str] = set()
        if "location_type" in stops:
            invalid = ~pd.to_numeric(stops["stop_lat"], errors="coerce").between(
                -90, 90
            ) | ~pd.to_numeric(stops["stop_lon"], errors="coerce").between(-180, 180)
            unusable = stops.location_type.eq("1") & invalid
            candidates = set(stops.loc[unusable, "stop_id"]) - set(stops.loc[~unusable, "stop_id"])
            candidates.discard("")
            if "parent_station" in stops:
                # A platform's parent is optional. Entrances, nodes and boarding
                # areas can require their parent, so keep stations they reference.
                candidates -= set(stops.loc[~stops.location_type.isin(["", "0"]), "parent_station"])
        stop_time_counts = pd.Series(dtype="int64")
        duplicate_times = []
        if candidates or check_times or (conflict_ids and audit is not None):
            with self.open(self.members["stop_times.txt"]) as stream:
                for rows in pd.read_csv(
                    stream,
                    usecols=lambda col: col in STOP_TIME_SERVICE_FIELDS,
                    dtype=str,
                    keep_default_na=False,
                    chunksize=150_000,
                ):
                    if candidates and "stop_id" in rows:
                        candidates.difference_update(rows.stop_id.unique())
                    if check_times and "stop_sequence" in rows:
                        matched = rows.loc[rows.trip_id.isin(check_times)]
                        if not matched.empty:
                            duplicate_times.append(matched)
                    if audit is not None and duplicate_ids:
                        counts = rows.loc[rows.trip_id.isin(duplicate_ids), "trip_id"]
                        stop_time_counts = stop_time_counts.add(counts.value_counts(), fill_value=0)
        if duplicate_times:
            # Stop times are keyed by trip ID, so a single visit per sequence
            # belongs to either copy of a trip with matching route and service.
            visits = pd.concat(duplicate_times).drop_duplicates()
            conflicts = visits.duplicated(["trip_id", "stop_sequence"], keep=False)
            conflict_ids.update(visits.loc[conflicts, "trip_id"])
        if not duplicates.empty:
            self.quarantined_trips = conflict_ids
            self.quarantined_trip_rows = services.loc[services.trip_id.isin(conflict_ids)]
            ambiguous = trips.trip_id.isin(conflict_ids)
            kept_duplicates = duplicates.loc[~duplicates.trip_id.isin(conflict_ids)]
            distinct = kept_duplicates.drop_duplicates()
            if len(distinct) < len(kept_duplicates):
                report["identical_trip_rows"] = {trips_name: len(kept_duplicates) - len(distinct)}
            different = distinct.trip_id.duplicated()
            if different.any():
                report["trip_metadata_duplicates"] = {
                    trips_name: int(different.sum()),
                    "trip_ids": sorted(distinct.loc[different, "trip_id"].unique()),
                }
            # Preserve the first source row and its original place in the table.
            retained = trips.loc[~ambiguous].drop_duplicates("trip_id")
            self._repaired[self.members[trips_name]] = retained
        if conflict_ids:
            # The event query and clip both select stop times by retained trip ID.
            removed_times = stop_time_counts.loc[stop_time_counts.index.isin(conflict_ids)]
            counts = report["conflicting_trip_id"] = {
                trips_name: int(ambiguous.sum()),
                "stop_times.txt": int(removed_times.sum()),
                "frequencies.txt": 0,
                "trip_ids": sorted(conflict_ids),
            }
            name = "frequencies.txt"
            if name in self.members and self.getinfo(self.members[name]).file_size:
                windows = self.table(name)
                mask = windows["trip_id"].isin(conflict_ids)
                counts[name] = int(mask.sum())
                if mask.any():
                    self._repaired[self.members[name]] = windows.loc[~mask]
        if candidates and "transfers.txt" in self.members:
            transfers = self.table("transfers.txt")
            for field in ("from_stop_id", "to_stop_id"):
                if field in transfers:
                    candidates.difference_update(transfers[field].unique())
        if candidates:
            # These malformed stations contribute no scheduled visit. Preserve
            # the separately geocoded platforms and detach their optional link.
            drop = stops.stop_id.isin(candidates)
            fixed = stops.loc[~drop].copy()
            parents = 0
            if "parent_station" in fixed:
                detach = fixed.parent_station.isin(candidates)
                parents = int(detach.sum())
                fixed.loc[detach, "parent_station"] = ""
            self._repaired[self.members["stops.txt"]] = fixed
            report["unusable_nonboarding_stations"] = {
                "stops.txt": int(drop.sum()),
                "parent_station": parents,
            }
