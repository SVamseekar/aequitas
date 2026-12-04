"""Metropolitan IRIS weekday 2SFCA and buffered regional r5py destination reach.

2SFCA mirrors England: 400 m Euclidean catchment between IRIS centroid and stop,
uniform weight inside it (no distance decay), supply = dated weekday departures,
demand = IRIS population. ``sfca_score_norm`` = score / France-wide max, so [0, 1].

Reach mirrors England's r5py request: walk + transit, departure 08:00 local on the
shared national reference weekday, r5py's 10-minute window and median, 45-minute
cap, destinations clipped to the origin bbox plus 40 km. Origins with no walk link
within R5's 1,600 m link radius get null counts and a ``reason``, never zeros.
Each IRIS routes from up to three populated cell pieces (``iris_origins.parquet``);
its counts are the population-weighted mean over the routed ones.

Run: ``uv run --with osmium python -m aequitas.france.reach --supply-only`` then
``... --region ile-de-france`` per region. Use ``... --assemble`` with all 13
regional parquets to write national ``reach_france.parquet`` and England's
``france/access_times.parquet`` contract (jobs, gp, school).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import os
import shutil
import sqlite3
import zlib
from collections.abc import Callable, Mapping
from contextlib import closing, suppress
from datetime import datetime, timedelta
from glob import glob
from importlib.metadata import version
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Protocol
from zipfile import BadZipFile, ZipFile

import numpy as np
import pandas as pd
from loguru import logger
from pyproj import Transformer
from scipy.spatial import cKDTree

from aequitas.analytics.accessibility import compute_2sfca
from aequitas.analytics.reach import (
    BUFFER_KM,
    CUTOFFS_MIN,
    JAVA_HINT,
    R5_UNREACHABLE,
    _minutes_from_travel_time,
    clip_destinations,
    reach_output_path,
)
from aequitas.analytics.reach import DEST_TYPES as ENGLAND_DEST_TYPES
from aequitas.core import gtfs_calendar as calendar
from aequitas.core.datastore import data_dir
from aequitas.core.timing import StageTimer, run_timings
from aequitas.france.constants import ALL_PT_ROUTE_TYPES, REGION_NAME_BY_SLUG
from aequitas.france.demographics import ORIGINS_FILE, write_processed_origins
from aequitas.france.destinations import (
    DEST_TYPES,
    atomic_json,
    atomic_parquet,
    metropolitan,
    sha256,
)
from aequitas.france.gtfs_repair import Audit, ScheduleFeed, catalogue_agency_url

if TYPE_CHECKING:
    import geopandas as gpd
    from shapely.geometry import Point


type Bounds = tuple[float, float, float, float]
type MinuteMatrix = Callable[[pd.DataFrame], np.ndarray]


class Router(Protocol):
    def routable(self, origins: pd.DataFrame) -> pd.Series: ...
    def matrix(
        self, origins: pd.DataFrame, destinations: pd.DataFrame, day: str
    ) -> pd.DataFrame: ...


COUNT_COLS = [f"t_{minutes}" for minutes in CUTOFFS_MIN]
GTFS_REQUIRED = {"routes.txt", "trips.txt", "stops.txt", "stop_times.txt"}
CATCHMENT_M = 400
MAX_OD_PAIRS = 2_000_000
REGIONAL_BATCH_SIZE = 256
OSM_WAY_KEYS = ("highway", "public_transport", "railway")
ROUTER_VERSION = "fr3-r5-v3"
DEPARTURE_TIME = "T08:00"
DEPARTURE_WINDOW_MINUTES = 10
TRAVEL_PERCENTILE = 50
TRANSPORT_MODES = ("TRANSIT", "WALK")
WALK_SPEED_KPH = 3.6
MAX_TRAVEL_MINUTES = 45
CACHED_UNREACHABLE = 255
SITE_COORDS = ["lon", "lat"]
# Bump when GTFS repair or event extraction changes feed admission or departures.
GTFS_EVENT_VERSION = 3
GTFS_CLIP_VERSION = 10
OSM_CUT_VERSION = 3
MOTOR_ONLY_HIGHWAYS = frozenset({"motorway", "motorway_link"})
CLOSED_ACCESS = frozenset({"private", "no"})
FOOT_ALLOWED = frozenset({"yes", "designated", "permissive"})


def _keyed(frame: pd.DataFrame, key: str, name: str) -> pd.DataFrame:
    """Drop blank keys and exact repeats. Conflicting repeats make the feed unusable."""
    frame = frame.loc[frame[key].str.strip().ne("")].drop_duplicates()
    if frame[key].duplicated().any():
        raise ValueError(f"conflicting duplicate {key} in {name}")
    return frame


def _services(feed: ScheduleFeed) -> pd.DataFrame:
    routes = feed.table("routes.txt").filter(
        items=["route_id", "route_type", "route_short_name", "route_long_name"]
    )
    routes = routes.loc[pd.to_numeric(routes.route_type, errors="coerce").isin(ALL_PT_ROUTE_TYPES)]
    trips = feed.table("trips.txt")[["trip_id", "route_id", "service_id"]]
    trips = _keyed(trips, "trip_id", "trips.txt")
    return trips.merge(
        _keyed(routes, "route_id", "routes.txt"), on="route_id", validate="many_to_one"
    )


def _nap_catalogue(raw: Path) -> dict[str, dict]:
    catalog = json.loads((raw / "nap_gtfs_catalog.json").read_text(encoding="utf-8"))
    return {str(entry["resource_id"]): entry for entry in catalog}


def _calendar_index(raw: Path) -> tuple[str, dict]:
    """Pin local catalog resources and use the shared national weekday selection."""
    import duckdb

    info = _nap_catalogue(raw)
    dates, records, seen = {}, {}, {}
    for path in sorted((raw / "nap_gtfs").glob("*.zip")):
        detail = info.get(path.stem, {})
        row = records[path.name] = {"url": detail.get("url"), "sha256": sha256(path)}
        if detail.get("page_url"):
            row["page_url"] = detail["page_url"]
        if not detail or detail.get("is_available") is False:
            row["reason"] = "outside_current_available_catalog"
            continue
        # IDFM and TCL also distribute modified copies of the same service.
        if path.stem in {"84305", "84306", "81943"}:
            row["reason"] = "modified_copy_of_publisher_timetable"
            continue
        repairs: Audit = {}
        try:
            with ScheduleFeed(path) as feed:
                members = feed.members
                if not members.keys() >= GTFS_REQUIRED:
                    row["reason"] = "incomplete_gtfs"
                    continue
                with feed.open(members["stop_times.txt"]) as times:
                    columns = pd.read_csv(times, nrows=0).columns
                if not {"trip_id", "stop_id", "departure_time"} <= set(columns):
                    row["reason"] = "no_fixed_stop_departure_timetable"
                    continue
                signature = tuple(
                    (k, feed.getinfo(members[k]).CRC, feed.getinfo(members[k]).file_size)
                    for k in sorted(
                        GTFS_REQUIRED
                        | (
                            {"calendar.txt", "calendar_dates.txt", "frequencies.txt"}
                            & members.keys()
                        )
                    )
                )
                if signature in seen:
                    row["reason"] = "same_timetable_as_" + seen[signature]
                    continue
                feed.repair(repairs, agency_url=catalogue_agency_url(detail))
                trips = _services(feed)
                _keyed(
                    feed.table("stops.txt")[["stop_lat", "stop_lon", "stop_id"]],
                    "stop_id",
                    "stops.txt",
                )
                counts = calendar.eligible_trip_counts(feed, trips, country="france")
                overrides = calendar.reference_date_overrides(path.name)
                if "weekday" in overrides:
                    counts = counts.loc[counts.index == pd.Timestamp(overrides["weekday"])]
                dates[path.name] = counts
                seen[signature] = path.name
        except (
            BadZipFile,
            ValueError,
            KeyError,
            pd.errors.ParserError,
            duckdb.BinderException,  # a calendar table lacks a required column
        ) as exc:
            row["reason"] = f"invalid_gtfs: {exc}"
        if repairs:
            row["repairs"] = repairs
    day = calendar.choose_national_reference_dates(dates.values())["weekday"]
    if day is None:
        raise ValueError("No active French reference weekday in NAP feeds")
    for name, counts in dates.items():
        if pd.Timestamp(day) not in counts.index:
            records[name]["reason"] = "inactive_on_shared_reference_weekday"
    return day, records


def _events(path: Path, day: str, target: Path) -> None:
    """Bound memory by aggregating each chunk before merging within a feed."""
    with ScheduleFeed(path) as feed:
        feed.repair()
        trips = _services(feed)
        flags = calendar.load_trip_flags(
            feed, trips, country="france", national_dates={"weekday": day}
        )
        if flags.attrs[calendar.REFERENCE_DATES][path.name]["weekday"] != day:
            raise ValueError(f"Reference date drift for {path.name}")
        route = trips.get("route_short_name", pd.Series("", index=trips.index)).replace("", pd.NA)
        route = (
            route.fillna(trips.get("route_long_name", trips.route_id))
            .replace("", pd.NA)
            .fillna(trips.route_id)
        )
        trips = trips.assign(line=trips.route_type + "/" + route.str.strip().str.casefold())
        stops = _keyed(
            feed.table("stops.txt")[["stop_lat", "stop_lon", "stop_id"]],
            "stop_id",
            "stops.txt",
        )
        stops = stops.rename(columns={"stop_lat": "lat", "stop_lon": "lon"})
        for col in ("lat", "lon"):
            stops[col] = pd.to_numeric(stops[col], errors="coerce")
        stops = stops.loc[metropolitan(stops)]
        keys = ["lat", "lon", "line", "dep_min"]
        parts = []
        for chunk in calendar.stop_departure_chunks(
            feed,
            feed.members["stop_times.txt"],
            flags[["weekday"]],
            calendar.read_frequencies(feed),
            chunk_size=150_000,
        ):
            active = chunk.loc[chunk.weekday & chunk.dep_min.notna()]
            rows = active.merge(trips[["trip_id", "line"]], on="trip_id", validate="many_to_one")
            rows = rows.merge(stops, on="stop_id", validate="many_to_one")
            if not rows.empty:
                parts.append(
                    rows.groupby(keys, sort=False).size().rename("departures").reset_index()
                )
        if parts:
            events = (
                pd.concat(parts, ignore_index=True)
                .groupby(keys, as_index=False, sort=False)
                .departures.sum()
            )
        else:
            events = pd.DataFrame(
                {
                    k: pd.Series(dtype="string" if k == "line" else "float64")
                    for k in [*keys, "departures"]
                }
            )
        atomic_parquet(events, target)


def sfca_scores(origins: pd.DataFrame, supply: pd.DataFrame) -> pd.DataFrame:
    """Uniform 400 m catchments in Lambert-93. Scale by the metropolitan maximum
    on the FR-3 unit interval, preserving every positive raw score.
    """
    if supply.empty:
        raise ValueError("No dated NAP stop supply")
    transform = Transformer.from_crs(4326, 2154, always_xy=True)

    def coords(frame: pd.DataFrame) -> np.ndarray:
        return np.column_stack(transform.transform(frame.lon.to_numpy(), frame.lat.to_numpy()))

    out = origins[["iris_code", "region"]].copy()
    valid = metropolitan(origins)
    demand = origins.loc[valid]
    pop = pd.to_numeric(demand.population, errors="coerce").to_numpy(dtype=float)
    known = np.isfinite(pop) & (pop >= 0)
    xy, stops = coords(demand), coords(supply)
    capacity = supply.departures.to_numpy(dtype=float)
    if not metropolitan(supply).all() or not np.isfinite(capacity).all() or (capacity < 0).any():
        raise ValueError("Invalid dated stop supply")
    values = compute_2sfca(xy, np.where(known, pop, 0), stops, capacity, catchment_m=CATCHMENT_M)
    # Unknown population contaminates both steps for stops sharing its catchment.
    incomplete = ~known
    if incomplete.any():
        affected = cKDTree(xy[incomplete]).query(stops)[0] <= CATCHMENT_M
        if affected.any():
            incomplete = incomplete | (cKDTree(stops[affected]).query(xy)[0] <= CATCHMENT_M)
    values[incomplete] = np.nan
    out["sfca_score"] = np.nan
    out.loc[valid, "sfca_score"] = values
    scale = out.sfca_score.max()
    out["sfca_score_norm"] = out.sfca_score / scale if scale > 0 else out.sfca_score
    out.attrs["sfca_scale"] = float(scale)
    out["sfca_reason"] = pd.Series(pd.NA, index=out.index, dtype="string")
    out.loc[~valid, "sfca_reason"] = "missing_or_invalid_origin"
    out.loc[demand.index[incomplete], "sfca_reason"] = "unknown_catchment_population"
    return out


def prepare_supply(raw: Path, processed: Path, origins: pd.DataFrame) -> dict:
    import duckdb

    cache = processed / "fr3_cache"
    with StageTimer("france", "fr3.calendar"):
        day, records = _calendar_index(raw)
    paths = []
    with StageTimer("france", "fr3.stop_departures"):
        for name, row in records.items():
            if "reason" in row:
                continue
            path = raw / "nap_gtfs" / name
            target = cache / f"events-v{GTFS_EVENT_VERSION}" / day / (row["sha256"] + ".parquet")
            if not target.exists():
                _events(path, day, target)
                if sha256(path) != row["sha256"]:
                    raise RuntimeError(f"NAP feed changed during computation: {name}")
            paths.append(str(target))
            row["events"] = str(target.relative_to(processed))
    with StageTimer("france", "fr3.2sfca"):
        if not paths:
            raise ValueError("No dated GTFS inputs")
        with duckdb.connect(":memory:") as db:
            db.execute("SET memory_limit='768MB'")
            db.execute("SET threads=2")
            # For matching route, location and minute use the largest within-feed
            # multiplicity. This drops copied services and preserves simultaneous trips.
            supply = db.execute(
                """
                SELECT lat,lon,sum(n) departures FROM (
                    SELECT lat,lon,line,dep_min,max(departures) n FROM read_parquet(?)
                    GROUP BY ALL
                ) GROUP BY lat,lon
            """,
                [paths],
            ).df()
            bounds = (
                db.execute(
                    """
                SELECT filename,min(lon) west,min(lat) south,max(lon) east,max(lat) north
                FROM read_parquet(?, filename=true) GROUP BY filename
            """,
                    [paths],
                )
                .df()
                .set_index("filename")
            )
        for row in records.values():
            if "events" in row:
                key = str(processed / row["events"])
                if key in bounds.index:
                    row["bounds"] = bounds.loc[key].tolist()
        scores = sfca_scores(origins, supply)
        scores["reference_date"] = day
        snapshot = {
            "event_version": GTFS_EVENT_VERSION,
            "weekday": day,
            "origins_sha256": sha256(processed / "iris_table.parquet"),
            "origin_geometry_sha256": _origin_geometry_sha(load_origin_points(processed, origins)),
            "feeds": records,
        }
        scores.attrs["snapshot"] = hashlib.sha256(
            json.dumps(snapshot, sort_keys=True).encode()
        ).hexdigest()
        atomic_parquet(scores, processed / "iris_2sfca.parquet")
        atomic_json(snapshot, cache / "schedule.json")
    return snapshot


def _load_supply_schedule(cache: Path) -> dict:
    schedule = json.loads((cache / "schedule.json").read_text(encoding="utf-8"))
    if schedule.get("event_version") != GTFS_EVENT_VERSION:
        raise ValueError("Stale GTFS supply snapshot. Re-run --supply-only.")
    return schedule


def load_origins(processed: Path) -> pd.DataFrame:
    origins = pd.read_parquet(
        processed / "iris_table.parquet",
        columns=["iris_code", "region", "lat", "lon", "population"],
    )
    if origins.iris_code.isna().any() or origins.iris_code.duplicated().any():
        raise ValueError("IRIS origin keys must be unique and non-null")
    # Recover absent region labels from the official same-department mapping.
    dep = origins.iris_code.str[:2]
    mapping = origins.loc[origins.region.isin(REGION_NAME_BY_SLUG), ["region"]].assign(dep=dep)
    lookup = mapping.drop_duplicates().set_index("dep").region
    if lookup.index.is_unique:
        missing = ~origins.region.isin(REGION_NAME_BY_SLUG)
        origins.loc[missing, "region"] = dep.loc[missing].map(lookup)
    return origins


def load_origin_points(processed: Path, origins: pd.DataFrame) -> pd.DataFrame:
    """One routing row per IRIS origin, keyed ``<iris_code>#<rank>`` in ``iris_code``.

    ``parent_iris`` holds the IRIS code and ``weight`` the piece's population share among
    the chosen pieces. Rank 0 must equal the IRIS origin. Without the processed list,
    each IRIS routes from its single origin. The result records the digest of the bytes read.
    """
    path = processed / ORIGINS_FILE
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        data = None
    if data is None:
        logger.warning("No {}: routing one origin per IRIS", path)
        table = origins[["iris_code", "lat", "lon"]].assign(origin_rank=0, weight=1.0)
    else:
        table = pd.read_parquet(
            BytesIO(data), columns=["iris_code", "origin_rank", "lat", "lon", "weight"]
        )
        table = table.loc[table.iris_code.isin(origins.iris_code)]
        absent = int((~origins.iris_code.isin(table.iris_code)).sum())
        if absent:
            raise ValueError(f"{absent} IRIS missing from {path.name}. Re-run --supply-only.")
        totals = table.groupby("iris_code").weight.sum()
        if (
            table.duplicated(["iris_code", "origin_rank"]).any()
            or not table.weight.gt(0).all()
            or not np.allclose(totals, 1)
        ):
            raise ValueError(f"Invalid origin ranks or weights in {path.name}")
        first = table.loc[table.origin_rank.eq(0)].set_index("iris_code")
        if not np.allclose(
            first.reindex(origins.iris_code)[["lat", "lon"]].to_numpy(dtype=float),
            origins[["lat", "lon"]].to_numpy(dtype=float),
            rtol=0,
            atol=1e-7,
            equal_nan=True,
        ):
            raise ValueError(f"{path.name} and iris_table origins disagree. Re-run --supply-only.")
    table = table.merge(origins[["iris_code", "region"]], on="iris_code", validate="many_to_one")
    table = table.sort_values(["iris_code", "origin_rank"]).reset_index(drop=True)
    starts = table.assign(
        parent_iris=table.iris_code,
        iris_code=table.iris_code + "#" + table.origin_rank.astype(int).astype(str),
    )
    starts.attrs["origin_file_sha256"] = (
        hashlib.sha256(data).hexdigest() if data is not None else None
    )
    return starts


def _origin_geometry_sha(starts: pd.DataFrame) -> str:
    """Hash the sorted IRIS/rank keys and coordinates independently of weights."""
    digest = hashlib.sha256(json.dumps(starts.iris_code.tolist()).encode())
    coords = starts[["lat", "lon"]].to_numpy(dtype="<f8", na_value=np.nan, copy=True)
    coords[np.isnan(coords)] = np.nan
    coords[coords == 0] = 0.0
    digest.update(coords.tobytes())
    return digest.hexdigest()


def combine_origins(counts: pd.DataFrame, starts: pd.DataFrame) -> pd.DataFrame:
    """Reduce per-origin counts to the population-weighted mean per IRIS and destination type.

    Unrouted origins are unknown, not zero: weights renormalise over the routed ones.
    An IRIS with no routed origin keeps null counts and its first origin's reason.
    """
    meta = starts[["iris_code", "parent_iris", "origin_rank", "weight"]]
    rows = counts.drop(columns="iris_code").merge(
        meta.rename(columns={"iris_code": "lsoa"}), on="lsoa", validate="many_to_one"
    )
    rows = rows.sort_values(["parent_iris", "dest_type", "origin_rank"])
    rows["routed"] = rows.reason.isna()
    rows["used"] = rows.weight.where(rows.routed, 0.0)
    for column in COUNT_COLS:
        rows[column] = rows[column].astype("Float64").fillna(0) * rows.used
    group = rows.groupby(["parent_iris", "dest_type"], sort=False)
    out = group[[*COUNT_COLS, "used"]].sum()
    routed = group.routed.sum()
    # Rounding removes float noise from renormalised weights.
    out[COUNT_COLS] = out[COUNT_COLS].div(out.used.where(out.used > 0), axis=0).round(9)
    out[COUNT_COLS] = out[COUNT_COLS].astype("Float64").mask(routed.eq(0), axis=0)
    out["reason"] = group.reason.first().where(routed.eq(0)).astype("string")
    out["region"] = group.region.first()
    out["reference_date"] = group.reference_date.first()
    out["n_origins"] = group.size()
    out["n_origins_routed"] = routed.astype(int)
    out = out.drop(columns="used").reset_index().rename(columns={"parent_iris": "lsoa"})
    out["iris_code"] = out.lsoa
    return out


def routing_bounds(origins: pd.DataFrame) -> Bounds:
    located = origins.loc[metropolitan(origins)]
    if located.empty:
        raise ValueError("Region has no located origins")
    pad = BUFFER_KM / 111.32
    lon_pad = pad / math.cos(math.radians((located.lat.max() + located.lat.min()) / 2))
    return (
        located.lon.min() - lon_pad,
        located.lat.min() - pad,
        located.lon.max() + lon_pad,
        located.lat.max() + pad,
    )


def _in_box(frame: pd.DataFrame, bounds: Bounds) -> pd.Series:
    west, south, east, north = bounds
    return frame.lon.between(west, east) & frame.lat.between(south, north)


def _read_frequency_windows(
    rows: pd.DataFrame,
) -> tuple[dict[str, list[calendar.FrequencyWindow]], dict[str, list[str]]]:
    """Keep frequency templates identifiable even when all their rows are invalid."""
    headways = rows.get("headway_secs", pd.Series("", index=rows.index, dtype=str))
    headway = pd.to_numeric(headways, errors="coerce")
    start = calendar._gtfs_seconds(rows.start_time)
    end = calendar._gtfs_seconds(rows.end_time)
    valid_headway = headway.gt(0) & headway.mod(1).eq(0)
    valid_window = end.gt(start)
    windows: dict[str, list[calendar.FrequencyWindow]] = {
        trip_id: [] for trip_id in rows.trip_id.unique()
    }
    rejected: dict[str, list[str]] = {}
    for i, trip_id in enumerate(rows.trip_id):
        if not valid_headway.iat[i]:
            reason = f"invalid headway_secs {headways.iat[i]!r}"
        elif not valid_window.iat[i]:
            reason = f"invalid frequency window ending at {rows.end_time.iat[i]}"
        else:
            windows[trip_id].append(
                calendar.FrequencyWindow(int(start.iat[i]), int(end.iat[i]), int(headway.iat[i]))
            )
            continue
        rejected.setdefault(trip_id, []).append(
            f"Frequency trip {trip_id} at {rows.start_time.iat[i]}: {reason}"
        )
    return windows, rejected


def _frequency_instances(
    windows: dict[str, list[calendar.FrequencyWindow]],
    trip_ids: set[str],
    source_trip_ids: set[str],
) -> dict[str, dict[int, str]]:
    """Generate unique departures on the GTFS service clock for both exact_times values."""
    reserved = source_trip_ids.copy()
    instances = {}
    for trip_id in sorted(trip_ids.intersection(windows)):
        starts = {start for w in windows[trip_id] for start in range(w.start, w.end, w.headway)}
        departures = {}
        for start in sorted(starts):
            base = f"{trip_id}__f{start}"
            candidate = base
            suffix = 1
            while candidate in reserved:
                candidate = f"{base}_{suffix}"
                suffix += 1
            departures[start] = candidate
            reserved.add(candidate)
        instances[trip_id] = departures
    return instances


def _gtfs_clock(seconds: int) -> str:
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _expand_frequency_times(
    template: pd.DataFrame, departures: dict[int, str], excluded: list[str]
) -> pd.DataFrame:
    clocks = ["arrival_time", "departure_time"]
    seconds = template[clocks].apply(calendar._gtfs_seconds)
    first_stop = pd.to_numeric(template.stop_sequence).argmin()
    first_departure = seconds.departure_time.iat[first_stop]
    if not np.isfinite(first_departure):
        trip_id = template.trip_id.iat[0]
        raise ValueError(f"Missing or invalid first departure for frequency trip {trip_id}")
    earliest_clock = seconds.min().min()
    for start, trip_id in list(departures.items()):
        if earliest_clock + (start - first_departure) < 0:
            excluded.append(f"Frequency trip {trip_id}: negative shifted stop time")
            del departures[start]
    shifts = np.array(list(departures)) - first_departure
    expanded = template.iloc[np.tile(np.arange(len(template)), len(departures))].copy()
    expanded["trip_id"] = np.repeat(list(departures.values()), len(template))
    # Keep missing intermediate clocks for R5's stop-time interpolation.
    for column in clocks:
        shifted = np.add.outer(shifts, seconds[column].to_numpy()).ravel()
        expanded[column] = [
            _gtfs_clock(int(second)) if np.isfinite(second) else original
            for original, second in zip(expanded[column], shifted, strict=True)
        ]
    return expanded


def _regional_quarantined_trips(
    feed: ScheduleFeed, trip_ids: set[str], routes: pd.Series, day: str | None,
) -> list[str]:
    rows = feed.quarantined_trip_rows
    rows = rows.loc[rows.trip_id.isin(trip_ids) & rows.route_id.isin(routes)]
    if day is not None and not rows.empty:
        # A conflicting ID can name multiple services, so test every service once.
        services = rows[["service_id"]].drop_duplicates().assign(trip_id=lambda r: r.service_id)
        flags = calendar.load_trip_flags(
            feed, services, country="france", national_dates={"weekday": day}, frequencies={},
        )
        if flags.attrs[calendar.REFERENCE_DATES][Path(str(feed.filename)).name]["weekday"] != day:
            return []
        rows = rows.loc[rows.service_id.isin(flags.index[flags.weekday])]
    return sorted(rows.trip_id.unique())


def clip_gtfs(
    source: Path, bounds: Bounds, target: Path, day: str | None = None, *,
    excluded: list[str] | None = None,
    repairs: dict[str, int] | None = None,
    catalog_entry: Mapping[str, object] | None = None,
) -> bool:
    """Clip the timetable to the buffered box and turn frequencies into scheduled trips."""
    from zipfile import ZIP_DEFLATED

    excluded = excluded if excluded is not None else []
    if catalog_entry is None and source.parent.name == "nap_gtfs":
        with suppress(FileNotFoundError):
            catalog_entry = _nap_catalogue(source.parent.parent).get(source.stem)
    agency_url = catalogue_agency_url(catalog_entry or {})
    with ScheduleFeed(source) as feed, TemporaryDirectory(dir=target.parent) as temp:
        feed.repair(agency_url=agency_url)
        members = feed.members
        read = feed.table

        stops = read("stops.txt").drop_duplicates("stop_id")
        coords = stops[["stop_lon", "stop_lat"]].apply(pd.to_numeric, errors="coerce")
        coords.columns = ["lon", "lat"]
        stops_inside = stops.loc[_in_box(coords, bounds)]
        if stops_inside.empty:
            return False
        routes = read("routes.txt")
        routes = routes.loc[
            pd.to_numeric(routes.route_type, errors="coerce").isin(ALL_PT_ROUTE_TYPES)
        ]
        trips = read("trips.txt")
        source_trip_ids = set(trips.trip_id) | feed.quarantined_trips
        trips = trips.loc[trips.route_id.isin(routes.route_id)].drop(
            columns=["shape_id"], errors="ignore"
        )
        windows, invalid = {}, {}
        if "frequencies.txt" in members and feed.getinfo(members["frequencies.txt"]).file_size:
            windows, invalid = _read_frequency_windows(read("frequencies.txt"))
        if day is not None:
            flags = calendar.load_trip_flags(
                feed, trips, country="france", national_dates={"weekday": day},
                frequencies={trip_id: periods for trip_id, periods in windows.items() if periods},
            )
            if flags.attrs[calendar.REFERENCE_DATES][source.name]["weekday"] != day:
                if not feed.quarantined_trips:
                    return False
                trips = trips.iloc[:0]
            else:
                trips = trips.loc[trips.trip_id.isin(flags.index[flags.weekday])]
        elif feed.quarantined_services:
            unsupported = feed.quarantined_services
            if "calendar_dates.txt" in members:
                dates = read("calendar_dates.txt")
                unsupported = unsupported.difference(
                    dates.loc[dates.exception_type.eq("1"), "service_id"]
                )
            trips = trips.loc[~trips.service_id.isin(unsupported)]
        trip_ids, stop_ids = set(trips.trip_id), set(stops_inside.stop_id)
        candidates = trip_ids | feed.quarantined_trips
        counts = pd.Series(dtype="int64")
        with feed.open(members["stop_times.txt"]) as stream:
            for chunk in pd.read_csv(
                stream,
                usecols=["trip_id", "stop_id"],
                dtype=str,
                keep_default_na=False,
                chunksize=150_000,
            ):
                inside = chunk.loc[chunk.stop_id.isin(stop_ids) & chunk.trip_id.isin(candidates)]
                counts = counts.add(inside.trip_id.value_counts(), fill_value=0)
        regional_ids = set(counts.index[counts >= 2])
        trips = trips.loc[trips.trip_id.isin(regional_ids)]
        if trips.empty:
            quarantined = regional_ids & feed.quarantined_trips
            if quarantined:
                lost = _regional_quarantined_trips(feed, quarantined, routes.route_id, day)
                if lost:
                    excluded.append(
                        "No regional trips remain after quarantining conflicting trip IDs: "
                        + ", ".join(lost)
                    )
            return False
        agency = read("agency.txt").drop_duplicates()
        trip_ids = set(trips.trip_id)
        for trip_id in sorted(trip_ids.intersection(invalid)):
            excluded.extend(invalid[trip_id])
        instances = _frequency_instances(windows, trip_ids, source_trip_ids)
        staged = Path(temp) / source.name
        with ZipFile(staged, "w", compression=ZIP_DEFLATED, compresslevel=1) as output:
            used = set()
            templates = []
            active_templates = {trip_id for trip_id, departures in instances.items() if departures}
            with (
                feed.open(members["stop_times.txt"]) as times,
                output.open("stop_times.txt", "w", force_zip64=True) as stream,
            ):
                header = True
                for chunk in pd.read_csv(
                    times, dtype=str, keep_default_na=False, chunksize=150_000
                ):
                    # Keep the full template, including its original first stop, across chunks.
                    keep = chunk.trip_id.isin(trip_ids) & chunk.stop_id.isin(stop_ids)
                    if active_templates:
                        active = chunk.trip_id.isin(active_templates)
                        if active.any():
                            templates.append(chunk.loc[active])
                    if instances:
                        keep &= ~chunk.trip_id.isin(instances)
                    retained = chunk.loc[keep]
                    retained.to_csv(stream, header=header, index=False)
                    used.update(retained.stop_id.unique())
                    header = False
                if templates:
                    for trip_id, template in pd.concat(templates).groupby("trip_id", sort=False):
                        expanded = _expand_frequency_times(template, instances[trip_id], excluded)
                        expanded.to_csv(stream, header=False, index=False)
                        used.update(expanded.stop_id.unique())
            instance_ids = {
                trip_id: list(departures.values())
                for trip_id, departures in instances.items()
                if departures
            }
            dropped_templates = instances.keys() - instance_ids.keys()
            scheduled = trips.loc[~trips.trip_id.isin(dropped_templates)].copy()
            if scheduled.empty:
                return False
            if instance_ids:
                if "block_id" in scheduled:
                    scheduled.loc[scheduled.trip_id.isin(instance_ids), "block_id"] = ""
                replacements = scheduled.trip_id.map(instance_ids)
                scheduled["trip_id"] = replacements.fillna(scheduled.trip_id)
                scheduled = scheduled.explode("trip_id")
            routes = routes.loc[routes.route_id.isin(scheduled.route_id)]
            routes = routes.drop_duplicates("route_id")
            repaired_routes = 0
            if len(agency) > 1:
                # R5 requires an agency for each route in a multi-agency feed.
                agency_ids = routes.get("agency_id", pd.Series("", index=routes.index, dtype=str))
                known_agency_ids = set(agency.get("agency_id", pd.Series(dtype=str)).str.strip())
                missing_agency = agency_ids.str.strip().eq("") | ~agency_ids.str.strip().isin(
                    known_agency_ids
                )
                repaired_routes = int(missing_agency.sum())
                if repaired_routes:
                    synthetic_id = "aequitas_unassigned"
                    first_agency = agency.iloc[0]
                    synthetic = {
                        key: first_agency[key]
                        for key in ("agency_timezone", "agency_lang")
                        if key in first_agency
                    }
                    synthetic.update(
                        agency_id=synthetic_id,
                        agency_name="Unassigned (blank agency_id in source)",
                        agency_url=agency_url[1] if agency_url else "",
                    )
                    # Preserve any source agency already using the reserved ID.
                    source_agency_ids = set(agency.get("agency_id", ()))
                    if synthetic_id in source_agency_ids:
                        existing_ids = source_agency_ids | set(agency_ids)
                        source_id = f"{synthetic_id}_source"
                        while source_id in existing_ids:
                            source_id += "_"
                        agency = agency.assign(
                            agency_id=agency.agency_id.replace(synthetic_id, source_id)
                        )
                        agency_ids = agency_ids.replace(synthetic_id, source_id)
                    agency = pd.concat([agency, pd.DataFrame([synthetic])], ignore_index=True)
                    routes = routes.assign(agency_id=agency_ids.mask(missing_agency, synthetic_id))
            frames = {
                "trips.txt": scheduled.drop_duplicates("trip_id"),
                "routes.txt": routes,
                "agency.txt": agency,
            }
            for name in ("calendar.txt", "calendar_dates.txt"):
                if name in members:
                    frame = read(name)
                    frames[name] = frame.loc[frame.service_id.isin(scheduled.service_id)]
            if "feed_info.txt" in members:
                frames["feed_info.txt"] = read("feed_info.txt").assign(feed_id=source.stem)
            if "parent_station" in stops:
                used.update(stops.loc[stops.stop_id.isin(used), "parent_station"])
            frames["stops.txt"] = stops.loc[stops.stop_id.isin(used)]
            if "transfers.txt" in members:
                transfers = read("transfers.txt")
                scheduled_ids = set(scheduled.trip_id)
                for prefix in ("from", "to"):
                    for field, allowed in (
                        ("stop_id", used),
                        ("route_id", set(routes.route_id)),
                        ("trip_id", scheduled_ids),
                    ):
                        col = f"{prefix}_{field}"
                        if col in transfers:
                            if field == "trip_id" and instance_ids:
                                replacements = transfers[col].map(instance_ids)
                                transfers = transfers.assign(
                                    **{col: replacements.fillna(transfers[col])}
                                ).explode(col)
                            transfers = transfers.loc[
                                transfers[col].eq("") | transfers[col].isin(allowed)
                            ]
                frames["transfers.txt"] = transfers
            # R5 rejects a table that is present but empty (EmptyTableError) and
            # exact repeated rows (DuplicateKeyError). Repeats carry no service.
            required = {"agency.txt", "routes.txt", "trips.txt", "stops.txt"}
            for name, frame in frames.items():
                if name in required or not frame.empty:
                    output.writestr(name, frame.drop_duplicates().to_csv(index=False))
        staged.replace(target)
        if repaired_routes and repairs is not None:
            repairs["blank_agency_id"] = repaired_routes
        return True


class Tags(Protocol):
    def get(self, key: str) -> str | None: ...


def walkable_way(tags: Tags) -> bool:
    """Bar ways closed to walkers from the walk cut unless foot access is explicit.

    Motorways, motorroads, ``access=private|no`` and ``foot=no`` are closed. R5 can
    otherwise snap an origin onto such a way and find no walk route from it.
    """
    foot = tags.get("foot")
    if foot in FOOT_ALLOWED:
        return True
    motor_only = tags.get("highway") in MOTOR_ONLY_HIGHWAYS or tags.get("motorroad") == "yes"
    return not (motor_only or foot == "no" or tags.get("access") in CLOSED_ACCESS)


def regional_cut_path(
    raw: Path,
    cache: Path,
    slug: str,
    *,
    cut_inputs: tuple[str, Bounds | None] | None = None,
) -> Path:
    """Get the walk network path, reusing the PBF digest and bounds when supplied."""
    if cut_inputs is None:
        origins = load_origins(cache.parent)
        subset = origins.loc[origins.region.eq(slug)]
        located = subset.loc[metropolitan(subset)]
        bounds = routing_bounds(located) if not located.empty else None
        cut_inputs = (sha256(raw / "france-latest.osm.pbf"), bounds)
    pbf_digest, bounds = cut_inputs
    cut_key = hashlib.sha256(
        json.dumps([pbf_digest, bounds, OSM_WAY_KEYS, OSM_CUT_VERSION]).encode()
    ).hexdigest()
    # The walk network depends only on the PBF and the box, so counts reruns reuse it.
    # r5py caches networks by file basename, so the name carries the content key.
    return cache / "osm" / f"fr3-{slug}-{cut_key}.osm.pbf"


def extract_osm(
    pbf: Path,
    jobs: dict[str, tuple[Bounds, Path]],
    scratch: Path,
    *,
    expected_pbf_sha256: str | None = None,
) -> None:
    """Cut every missing regional walk network in one pass over the national PBF.

    ``jobs`` maps a region to ``(bounds, target)``. Ways tagged highway,
    public_transport or railway (streets, paths, platforms) whose envelope touches
    the buffered box are kept with all their nodes (complete ways), except those
    ``walkable_way`` bars. Relations are dropped: turn restrictions only affect car
    routing, which FR-3 does not use.
    """
    pending = {slug: job for slug, job in jobs.items() if not job[1].exists()}
    if not pending:
        return
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        import osmium
    except ImportError:
        # The osmium-tool CLI cannot express the walk-access filter, so it is no fallback.
        raise RuntimeError("Regional OSM cut needs pyosmium (uv run --with osmium)") from None
    # Windows keeps the osmium location index open briefly; do not fail the run on cleanup.
    with TemporaryDirectory(dir=scratch, ignore_cleanup_errors=True) as temp:
        staged = {slug: Path(temp) / f"{slug}.osm.pbf" for slug in pending}
        writers = {
            slug: osmium.BackReferenceWriter(
                str(path), ref_src=str(pbf), overwrite=True, remove_tags=False
            )
            for slug, path in staged.items()
        }
        boxes = [(slug, bounds) for slug, (bounds, _) in pending.items()]
        kept = dict.fromkeys(pending, 0)
        try:
            # The location index runs before the filters, so ways carry coordinates.
            ways = (
                osmium.FileProcessor(str(pbf), osmium.osm.NODE | osmium.osm.WAY)
                .with_locations(f"sparse_file_array,{Path(temp) / 'nodes.idx'}")
                .with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))
                .with_filter(osmium.filter.KeyFilter(*OSM_WAY_KEYS))
            )
            for way in ways:
                if not walkable_way(way.tags):
                    continue
                located = [ref.location for ref in way.nodes if ref.location.valid()]
                if not located:
                    continue
                lons = [loc.lon for loc in located]
                lats = [loc.lat for loc in located]
                low_lon, high_lon, low_lat, high_lat = min(lons), max(lons), min(lats), max(lats)
                for slug, (west, south, east, north) in boxes:
                    if (
                        high_lon >= west
                        and low_lon <= east
                        and high_lat >= south
                        and low_lat <= north
                    ):
                        writers[slug].add_way(way)
                        kept[slug] += 1
        finally:
            # Closing appends the referenced nodes from the source file.
            for writer in writers.values():
                writer.close()
            ways = None  # release the location index before the directory is removed
        if expected_pbf_sha256 is not None and sha256(pbf) != expected_pbf_sha256:
            raise ValueError(f"OSM PBF changed while extracting {pbf.name}. Retry the reach run.")
        for slug, (_, target) in pending.items():
            if not kept[slug]:
                raise ValueError(f"No OSM ways inside the {slug} routing box")
            logger.info("OSM extract {}: {} ways", slug, kept[slug])
            target.parent.mkdir(parents=True, exist_ok=True)
            # scratch may sit on another drive (Dell: C: SSD junction): copy next to the
            # target first, then rename atomically, so a killed copy never looks complete
            with TemporaryDirectory(dir=target.parent) as publish_dir:
                partial = Path(publish_dir) / target.name
                shutil.copyfile(staged[slug], partial)
                os.replace(partial, target)


def regional_feed_keys_for_clip(feed: Path, checked: dict[Path, str]) -> tuple[str, str]:
    """Return the feed name and SHA-256, reusing hashes within one planning or clipping pass."""
    if feed not in checked:
        checked[feed] = sha256(feed)
    return feed.name, checked[feed]


def regional_feed_keys(
    raw: Path, bounds: Bounds, schedule: dict, checked: dict[Path, str]
) -> list[tuple[Path, str]]:
    """Identify the dated clips by their source bytes and deterministic clip recipe."""
    keys = []
    west, south, east, north = bounds
    for name, row in schedule["feeds"].items():
        if "bounds" not in row:
            continue
        w, s, e, n = row["bounds"]
        if e < west or w > east or n < south or s > north:
            continue
        path = raw / "nap_gtfs" / name
        name, digest = regional_feed_keys_for_clip(path, checked)
        if digest != row["sha256"]:
            raise ValueError(f"Changed GTFS {name}. Re-run --supply-only.")
        recipe = [
            digest, schedule["weekday"], bounds, GTFS_EVENT_VERSION, GTFS_CLIP_VERSION,
            catalogue_agency_url(row),
        ]
        clip_key = hashlib.sha256(json.dumps(recipe).encode()).hexdigest()
        # r5py's working-copy cache keys files by basename across all networks.
        keys.append((path, f"fr3-{path.stem}-{clip_key}.zip"))
    return keys


def regional_gtfs(
    raw: Path, folder: Path, bounds: Bounds, schedule: dict, checked: dict[Path, str] | None = None
) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    gtfs = []
    checked = checked if checked is not None else {}
    for path, name in regional_feed_keys(raw, bounds, schedule, checked):
        target = folder / name
        if not target.exists():
            with TemporaryDirectory(dir=folder) as temp:
                staged = Path(temp) / name
                reasons: list[str] = []
                repairs: dict[str, int] = {}
                clipped = clip_gtfs(
                    path, bounds, staged, schedule["weekday"], excluded=reasons, repairs=repairs,
                    catalog_entry=schedule["feeds"][path.name],
                )
                if sha256(path) != checked[path]:
                    raise ValueError(
                        f"Changed GTFS {path.name} while clipping. Re-run --supply-only."
                    )
                if reasons or repairs:
                    report: dict[str, list[str] | dict[str, int]] = {"reasons": reasons}
                    if repairs:
                        report["repairs"] = repairs
                    atomic_json(report, target.with_suffix(".excluded.json"))
                if not clipped:
                    continue
                staged.replace(target)
        gtfs.append(target)
    return gtfs


def _java_major(home: str | Path) -> int:
    release = Path(home) / "release"
    if not release.is_file():
        return 0
    for line in release.read_text().splitlines():
        if line.startswith("JAVA_VERSION="):
            return int(line.split("=", 1)[1].strip('"').split(".")[0])
    return 0


def use_java21() -> str:
    """r5py 1.1 loads class files for Java 21. Pick an installed JDK >= 21 before JPype starts."""
    current = os.environ.get("JAVA_HOME", "")
    if current and _java_major(current) >= 21:
        return current
    homes = [
        *glob("/opt/homebrew/opt/openjdk@*/libexec/openjdk.jdk/Contents/Home"),
        *glob("/Library/Java/JavaVirtualMachines/*/Contents/Home"),
        *glob("/usr/lib/jvm/*"),
    ]
    usable = sorted((_java_major(home), home) for home in homes if _java_major(home) >= 21)
    if not usable:
        raise RuntimeError(JAVA_HINT)
    os.environ["JAVA_HOME"] = usable[0][1]
    logger.info("JAVA_HOME={} (Java {})", usable[0][1], usable[0][0])
    return usable[0][1]


def gtfs_lib_errors(path: Path) -> list[str]:
    """Load one feed with R5's own GTFS reader. r5py refuses any feed with errors."""
    use_java21()
    importlib.import_module("r5py")  # starts the JVM before any com.* import
    import com.conveyal.gtfs

    feed = com.conveyal.gtfs.GTFSFeed.writableTempFileFromGtfs(str(path))
    try:
        return [f"{error.errorType}: {error.getMessageWithContext()}" for error in feed.errors]
    finally:
        feed.close()


def r5_jar_fingerprint() -> str:
    """Hash the classpath r5py resolved from its CLI, config, or default."""
    use_java21()
    classpath = importlib.import_module("r5py.util.classpath").R5_CLASSPATH
    return sha256(Path(classpath).resolve(strict=True))


def write_r5check(
    folder: Path,
    verdicts: dict[str, str] | dict[str, list[str]],
    r5_version: str,
    router: str,
    *,
    r5_jar_sha256: str | None = None,
    filename: str = ".r5check.json",
) -> Path:
    path = folder / filename
    atomic_json(
        {
            "r5_version": r5_version,
            "router": router,
            "r5_jar_sha256": r5_jar_sha256,
            "verdicts": verdicts,
        },
        path,
    )
    return path


def read_r5check(
    path: Path, r5_version: str, router: str, *, r5_jar_sha256: str | None = None
) -> dict[str, str | list[str]] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or (
        data.get("r5_version"), data.get("router"), data.get("r5_jar_sha256")
    ) != (r5_version, router, r5_jar_sha256):
        return None
    verdicts = data.get("verdicts")
    return verdicts if isinstance(verdicts, dict) else None


def screen_gtfs(
    paths: list[Path],
    check: Callable[[Path], list[str]] = gtfs_lib_errors,
    *,
    r5_version: str,
    r5_jar_sha256: str,
) -> tuple[list[Path], dict[str, list[str]]]:
    """Keep feeds R5 loads cleanly. One bad feed would otherwise abort the whole region.

    Results are cached next to each content-keyed cut. Excluded feeds lose their
    service from the network, so counts can only be lower, never invented.
    """
    kept, excluded = [], {}
    for path in paths:
        sidecar = path.with_name(path.name + ".r5check.json")
        verdicts = read_r5check(sidecar, r5_version, ROUTER_VERSION, r5_jar_sha256=r5_jar_sha256)
        errors = verdicts.get(path.name) if verdicts is not None else None
        if not isinstance(errors, list):
            errors = list(check(path))
            write_r5check(
                path.parent,
                {path.name: errors},
                r5_version,
                ROUTER_VERSION,
                r5_jar_sha256=r5_jar_sha256,
                filename=sidecar.name,
            )
        if errors:
            excluded[path.name] = errors
            logger.warning("R5 cannot load {}: {}", path.name, errors[:3])
        else:
            kept.append(path)
    return kept, excluded


def unique_sites(points: pd.DataFrame) -> tuple[pd.DataFrame, np.ndarray]:
    """One row per distinct coordinate, and each point's position among those rows."""
    sites = points.drop_duplicates(["lon", "lat"])
    column = points.groupby(["lon", "lat"], sort=False, dropna=False).ngroup().to_numpy()
    return sites, column


def _r5_working_copy(source: Path, cache: Path) -> Path:
    """Stage local inputs before r5py's basename-based WorkingCopy opens them."""
    source = source.resolve(strict=True)
    target = cache / f"france-{source.name}"
    if target.is_symlink():
        if target.resolve() == source:
            return target
    elif target.is_file() and target.stat().st_size == source.stat().st_size:
        return target
    with TemporaryDirectory(dir=cache) as temp:
        staged = Path(temp) / "input"
        try:
            staged.symlink_to(source)
        except OSError:
            shutil.copyfile(source, staged)
        staged.replace(target)
    return target


class R5Router:
    """England's request in one JVM: one TravelTimeComputer per origin, on threads."""

    def __init__(self, pbf: Path, gtfs: list[Path]) -> None:
        jar_sha256 = r5_jar_fingerprint()
        import r5py
        from r5py.util import Config

        cache = Config().CACHE_DIR
        network_cache = cache / "aequitas-france" / jar_sha256
        network_cache.mkdir(parents=True, exist_ok=True)

        # r5py's serialized networks key on input bytes. Scope the read and
        # write paths to the JAR without changing r5py's process-wide config.
        class JarScopedNetwork(r5py.TransportNetwork):
            def _load_pickled_transport_network(self, path: Path) -> object:
                return super()._load_pickled_transport_network(network_cache / path.name)

            def _save_pickled_transport_network(
                self, transport_network: object, warnings_: list[str], path: Path
            ) -> None:
                super()._save_pickled_transport_network(
                    transport_network, warnings_, network_cache / path.name
                )

        self.network = JarScopedNetwork(
            _r5_working_copy(pbf, cache), [_r5_working_copy(path, cache) for path in gtfs]
        )
        self.r5 = r5py

    @staticmethod
    def _points(frame: pd.DataFrame, key: str) -> gpd.GeoDataFrame:
        import geopandas as gpd

        return gpd.GeoDataFrame(
            {"id": frame[key]}, geometry=gpd.points_from_xy(frame.lon, frame.lat), crs=4326
        )

    def routable(self, origins: pd.DataFrame) -> pd.Series:
        points = self._points(origins, "iris_code")
        snapped = self.network.snap_to_network(points.geometry)
        return snapped.geom_type.eq("Point") & ~snapped.is_empty

    def prepare_matrix(
        self,
        destinations: pd.DataFrame,
        day: str,
        *,
        threads: int | None = None,
        shared_sites: bool = True,
    ) -> MinuteMatrix:
        """Link the full regional inventory once. Each origin gets its own task clone.

        A new point set makes R5 rebuild its street linkage and egress cost tables,
        so one prepared request serves every batch of a region. With ``shared_sites``
        destinations at identical coordinates are routed once and share the result.
        ``threads`` defaults to half the CPUs, as England runs it. Neither option
        changes travel times.
        """
        import copy

        import com.conveyal.r5.analyst
        import joblib

        sites, column = destinations, np.arange(len(destinations))
        if shared_sites:
            sites, column = unique_sites(destinations)
        workers = threads or max(1, math.ceil((os.cpu_count() or 2) / 2))
        request = self.r5.RegionalTask(
            self.network,
            destinations=self._points(sites, "dest_id"),
            departure=datetime.fromisoformat(day + DEPARTURE_TIME),
            departure_time_window=timedelta(minutes=DEPARTURE_WINDOW_MINUTES),
            percentiles=[TRAVEL_PERCENTILE],
            transport_modes=[getattr(self.r5.TransportMode, mode) for mode in TRANSPORT_MODES],
            speed_walking=WALK_SPEED_KPH,
            max_time=timedelta(minutes=MAX_TRAVEL_MINUTES),
        )

        def one(geometry: Point) -> np.ndarray:
            task = copy.copy(request)
            task.origin = geometry
            result = com.conveyal.r5.analyst.TravelTimeComputer(
                task, self.network
            ).computeTravelTimes()
            minutes = np.array(result.travelTimes.getValues()[0], dtype="float64")
            minutes[(minutes == R5_UNREACHABLE) | (minutes < 0)] = np.nan
            return minutes

        def matrix(origins: pd.DataFrame) -> np.ndarray:
            geometry = self._points(origins, "iris_code").geometry
            rows = joblib.Parallel(prefer="threads", n_jobs=workers)(
                joblib.delayed(one)(point) for point in geometry
            )
            if any(len(row) != len(sites) for row in rows):
                raise ValueError("Incomplete R5 OD results")
            return np.stack(rows)[:, column] if rows else np.empty((0, len(destinations)))

        return matrix

    def matrix(self, origins: pd.DataFrame, destinations: pd.DataFrame, day: str) -> pd.DataFrame:
        """Reference path for equivalence tests: fresh request and explicit OD keys for
        each batch.
        """
        prepared = self.prepare_matrix(destinations, day, shared_sites=False)
        minutes = prepared(origins)
        return pd.DataFrame(
            {
                "from_id": np.repeat(origins.iris_code.to_numpy(), len(destinations)),
                "to_id": np.tile(destinations.dest_id.to_numpy(), len(origins)),
                "travel_time": minutes.ravel(),
            }
        )


def route_minutes(
    origins: pd.DataFrame,
    points: pd.DataFrame,
    router: Router | None,
    day: str,
    minute_matrix: MinuteMatrix | None,
) -> tuple[pd.Series, np.ndarray]:
    """Return null reasons and a complete OD matrix for the routable rows."""
    located = origins.loc[metropolitan(origins)]
    routable = located.iloc[:0]
    reason = pd.Series("missing_or_invalid_origin", index=origins.iris_code, dtype="string")
    if points.empty:
        reason.loc[located.iris_code] = "no_regional_destinations"
    elif router is None:
        reason.loc[located.iris_code] = "no_active_regional_timetable"
    elif not located.empty:
        routable = located.loc[router.routable(located)]
        reason.loc[located.iris_code] = "no_walk_link_to_network"
    reason.loc[routable.iris_code] = pd.NA
    shape = (len(routable), len(points))
    if routable.empty:
        return reason, np.empty(shape)
    if points.dest_id.duplicated().any():
        raise ValueError("Incomplete or duplicate R5 OD results")
    if minute_matrix is not None:
        minutes = minute_matrix(routable)
        if minutes.shape != shape:
            raise ValueError("Incomplete R5 OD results")
    else:
        matrix = pd.DataFrame(router.matrix(routable, points, day))
        keys = pd.MultiIndex.from_product([routable.iris_code, points.dest_id])
        actual = pd.MultiIndex.from_frame(matrix[["from_id", "to_id"]])
        if len(actual) != len(keys) or not actual.is_unique or not actual.isin(keys).all():
            raise ValueError("Incomplete or duplicate R5 OD results")
        times = _minutes_from_travel_time(matrix.set_index(["from_id", "to_id"]).travel_time)
        minutes = times.reindex(keys).to_numpy(dtype=float, na_value=np.nan).reshape(shape)
    return reason, minutes


def counts_from_minutes(
    origins: pd.DataFrame, points: pd.DataFrame, day: str, reason: pd.Series, minutes: np.ndarray
) -> pd.DataFrame:
    result = []
    for kind in DEST_TYPES:
        values = minutes[:, points.dest_type.eq(kind).to_numpy(dtype=bool)]
        counts = (
            pd.DataFrame(
                {
                    f"t_{t}": ((values >= 0) & (values <= min(t, MAX_TRAVEL_MINUTES))).sum(axis=1)
                    for t in CUTOFFS_MIN
                },
                index=reason.index[reason.isna()],
                dtype="Int64",
            )
            .reindex(origins.iris_code)
            .rename_axis("lsoa")
            .reset_index()
        )
        counts["reason"] = counts.lsoa.map(reason)
        result.append(counts.assign(dest_type=kind))
    frame = pd.concat(result, ignore_index=True)
    frame["iris_code"] = frame.lsoa
    frame["region"] = frame.lsoa.map(origins.set_index("iris_code").region)
    frame["reference_date"] = day
    return frame


def route_chunk(
    origins: pd.DataFrame,
    points: pd.DataFrame,
    router: Router | None,
    day: str,
    *,
    minute_matrix: MinuteMatrix | None = None,
) -> pd.DataFrame:
    reason, minutes = route_minutes(origins, points, router, day, minute_matrix)
    return counts_from_minutes(origins, points, day, reason, minutes)


def _validate_chunk(frame: pd.DataFrame, ids: list[str], day: str) -> None:
    keys = pd.MultiIndex.from_product([ids, DEST_TYPES])
    actual = pd.MultiIndex.from_frame(frame[["iris_code", "dest_type"]])
    if (
        not actual.is_unique
        or len(keys.difference(actual))
        or len(actual.difference(keys))
        or not frame.reference_date.eq(day).all()
        or not frame.iris_code.eq(frame.lsoa).all()
    ):
        raise ValueError("Unexpected FR-3 checkpoint keys or date")
    counts = frame[COUNT_COLS]
    if (
        not counts.isna().eq(frame.reason.notna(), axis=0).all().all()
        or not all(pd.api.types.is_integer_dtype(t) for t in counts.dtypes)
        or (counts < 0).any().any()
        or (counts.diff(axis=1) < 0).any().any()
    ):
        raise ValueError("Invalid FR-3 checkpoint counts")


def origin_keys(origins: pd.DataFrame) -> pd.Series:
    """Coordinate identity is independent of IRIS ID, rank, and population weight."""
    coordinates = origins[SITE_COORDS].to_numpy(dtype="<f8", na_value=np.nan).copy()
    coordinates[~metropolitan(origins).to_numpy(dtype=bool, na_value=False)] = np.nan
    return pd.Series(
        [hashlib.sha256(pair.tobytes()).digest() for pair in coordinates],
        index=origins.index,
        dtype=object,
    )


def has_uncached_origins(path: Path, origins: pd.DataFrame) -> bool:
    located = origins.loc[metropolitan(origins)]
    if located.empty:
        return False
    if not path.is_file():
        return True
    with closing(sqlite3.connect(path)) as db:
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'origin'").fetchone() is None:
            return True
        return any(
            db.execute("SELECT 1 FROM origin WHERE key = ?", (key,)).fetchone() is None
            for key in origin_keys(located)
        )


def route_batches(
    origins: pd.DataFrame,
    points: pd.DataFrame,
    day: str,
    folder: Path,
    make_router: Callable[[], Router | None],
    *,
    chunk_size: int = REGIONAL_BATCH_SIZE,
    legacy_matrix: bool = False,
) -> pd.DataFrame:
    """Commit complete origin rows in batches to a routing-input-keyed cache.

    R5 returns whole minutes. Store a compressed byte per site in coordinate
    order, so revised destination IDs, types and multiplicities can re-count
    the same minutes. A separate reason distinguishes null from zero.
    """
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    if points.empty:
        # Older checkpoints can contain empty minute rows marked as routed.
        return route_chunk(origins.sort_values("iris_code"), points, None, day)
    origins = origins.sort_values("iris_code").assign(key=lambda frame: origin_keys(frame))
    sites = points.drop_duplicates(SITE_COORDS).reset_index(drop=True)
    ordered_sites = sites.sort_values(SITE_COORDS)
    site_columns = pd.MultiIndex.from_frame(ordered_sites[SITE_COORDS]).get_indexer(
        pd.MultiIndex.from_frame(points[SITE_COORDS])
    )
    step = min(chunk_size, max(1, MAX_OD_PAIRS // max(1, len(points))))
    folder.mkdir(parents=True, exist_ok=True)
    router, minute_matrix, network_loaded = None, None, False
    pieces = []
    misses = 0
    with closing(sqlite3.connect(folder / "origins.sqlite3")) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS origin (
            key BLOB PRIMARY KEY, reason TEXT, minutes BLOB,
            CHECK ((reason IS NULL) != (minutes IS NULL))
        ) WITHOUT ROWID""")
        for start in range(0, len(origins), step):
            chunk = origins.iloc[start : start + step]
            unique = chunk.drop_duplicates("key")
            saved = {
                key: db.execute(
                    "SELECT reason, minutes FROM origin WHERE key = ?", (key,)
                ).fetchone()
                for key in unique.key
            }
            missing = unique.loc[unique.key.map(saved).isna()]
            if not missing.empty:
                misses += len(missing)
                if not network_loaded and metropolitan(missing).any():
                    with StageTimer("france", "fr3.r5_network"):
                        router = make_router()
                    network_loaded = True
                with StageTimer("france", "fr3.r5_batch", rows_in=len(missing)) as timer:
                    if minute_matrix is None and not legacy_matrix and not sites.empty:
                        prepare = getattr(router, "prepare_matrix", None)
                        if prepare is not None:
                            minute_matrix = prepare(sites, day)
                    reason, minutes = route_minutes(missing, sites, router, day, minute_matrix)
                    valid = (minutes >= 0) & (minutes <= MAX_TRAVEL_MINUTES)
                    if np.any(minutes[valid] != np.floor(minutes[valid])):
                        raise ValueError("Expected whole R5 travel minutes")
                    packed = np.where(valid, minutes, CACHED_UNREACHABLE).astype(np.uint8)
                    payloads = iter(
                        zlib.compress(row.tobytes(), level=1)
                        for row in packed[:, ordered_sites.index]
                    )
                    rows = [
                        (key, None, next(payloads)) if pd.isna(why) else (key, why, None)
                        for key, why in zip(missing.key, reason, strict=True)
                    ]
                    with db:
                        db.executemany("INSERT OR IGNORE INTO origin VALUES (?, ?, ?)", rows)
                    saved.update((key, (why, payload)) for key, why, payload in rows)
                    timer.rows_out = len(rows)
                logger.info(
                    "{} {}/{} origins processed",
                    chunk.region.iloc[0],
                    start + len(chunk),
                    len(origins),
                )
            reasons = pd.Series(
                [saved[key][0] for key in chunk.key], index=chunk.iris_code, dtype="string"
            )
            cached = np.frombuffer(
                b"".join(
                    zlib.decompress(saved[key][1]) for key in chunk.key[reasons.isna().to_numpy()]
                ),
                dtype=np.uint8,
            ).reshape((int(reasons.isna().sum()), len(sites)))
            frame = counts_from_minutes(chunk, points, day, reasons, cached[:, site_columns])
            _validate_chunk(frame, chunk.iris_code.tolist(), day)
            pieces.append(frame)
    logger.info("FR-3 origin cache: {} origin rows, {} coordinate misses", len(origins), misses)
    return pd.concat(pieces, ignore_index=True)


def run_reach(
    raw: Path,
    processed: Path,
    origins: pd.DataFrame,
    region: str | None = None,
    chunk_size: int = REGIONAL_BATCH_SIZE,
) -> None:
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    pbf = raw / "france-latest.osm.pbf"
    destinations = [processed / f"destinations_{kind}.parquet" for kind in DEST_TYPES]
    required = [pbf, *destinations]
    missing = [str(p) for p in required if not p.is_file()]
    if missing:
        raise FileNotFoundError("Missing French routing inputs: " + ", ".join(missing))
    cache = processed / "fr3_cache"
    schedule = _load_supply_schedule(cache)
    day = schedule["weekday"]
    scores = pd.read_parquet(processed / "iris_2sfca.parquet")
    schedule_id = hashlib.sha256(json.dumps(schedule, sort_keys=True).encode()).hexdigest()
    if (
        scores.attrs.get("snapshot") != schedule_id
        or sha256(processed / "iris_table.parquet") != schedule["origins_sha256"]
    ):
        raise ValueError("Origin or schedule snapshot changed. Re-run --supply-only.")
    all_starts = load_origin_points(processed, origins)
    # Legacy snapshots pin the file bytes. Current snapshots permit weight-only changes.
    origin_file_sha = all_starts.attrs["origin_file_sha256"]
    geometry_sha = schedule.get("origin_geometry_sha256")
    if geometry_sha is not None:
        origins_changed = _origin_geometry_sha(all_starts) != geometry_sha
    else:
        origins_changed = origin_file_sha != schedule.get("origin_points_sha256")
    if origins_changed:
        raise ValueError(f"Origin points changed for {ORIGINS_FILE}. Re-run --supply-only.")
    digests = [sha256(p) for p in required]
    pbf_digest = digests[0]
    r5_version = version("r5py")
    r5_jar_sha256 = r5_jar_fingerprint()
    # Every region records the same input snapshot ID. It includes the origin files,
    # destination inventories, and the source digests and recipes behind the regional
    # GTFS/OSM cut keys. Those cut keys themselves differ by region.
    identity = digests + [
        schedule_id,
        origin_file_sha,
        r5_version,
        r5_jar_sha256,
        BUFFER_KM,
        ROUTER_VERSION,
        GTFS_CLIP_VERSION,
        OSM_CUT_VERSION,
    ]
    run_id = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    logger.info("FR-3 run {} on reference weekday {}", run_id[:12], day)
    points = []
    for path, kind in zip(destinations, DEST_TYPES, strict=True):
        frame = pd.read_parquet(path, columns=["dest_id", "dest_type", "lon", "lat"])
        if (
            frame.empty
            or not frame.dest_type.eq(kind).all()
            or frame.dest_id.isna().any()
            or not metropolitan(frame).all()
        ):
            raise ValueError(f"Invalid or missing destination inventory: {path}")
        points.append(frame)
    points = pd.concat(points, ignore_index=True)
    if points.dest_id.duplicated().any() or points.dest_id.isin(origins.iris_code).any():
        raise ValueError("R5 point identifiers must be unique and disjoint from origin IDs")
    regions = [region] if region else sorted(origins.region.dropna().unique())
    if origins.region.isna().any() and not region:
        raise ValueError("Some metropolitan origins have unresolved region codes")
    jobs, extracts, checked_feeds = {}, {}, {}
    for slug in regions:
        subset = origins.loc[origins.region.eq(slug)]
        starts = all_starts.loc[all_starts.parent_iris.isin(subset.iris_code)]
        # Boxes and destination clips follow the IRIS origins; extra origins lie in the same IRIS.
        located = subset.loc[metropolitan(subset)]
        bounds = routing_bounds(located) if not located.empty else None
        # England's clip: origin bbox plus BUFFER_KM, inclusive edges.
        candidates = clip_destinations(points, located, BUFFER_KM)
        folder = cache / run_id / slug
        extract = regional_cut_path(raw, cache, slug, cut_inputs=(pbf_digest, bounds))
        cut_key = extract.name.removeprefix(f"fr3-{slug}-").removesuffix(".osm.pbf")
        feed_keys = regional_feed_keys(raw, bounds, schedule, checked_feeds) if bounds else []
        site_coords = candidates[SITE_COORDS].drop_duplicates().sort_values(SITE_COORDS)
        site_key = hashlib.sha256(site_coords.to_numpy(dtype="<f8").tobytes()).hexdigest()
        # ROUTER_VERSION covers the R5 integration and network screening.
        # Cut keys include the source digests, regional bounds and cutter versions.
        routing_key = hashlib.sha256(
            json.dumps(
                [
                    cut_key,
                    [name for _, name in feed_keys],
                    day,
                    site_key,
                    r5_version,
                    r5_jar_sha256,
                    ROUTER_VERSION,
                    DEPARTURE_TIME,
                    DEPARTURE_WINDOW_MINUTES,
                    TRAVEL_PERCENTILE,
                    TRANSPORT_MODES,
                    WALK_SPEED_KPH,
                    MAX_TRAVEL_MINUTES,
                ]
            ).encode()
        ).hexdigest()
        origin_cache = cache / "origin-minutes-v1" / slug / routing_key
        jobs[slug] = (starts, bounds, candidates, folder, extract, origin_cache)
        if (
            bounds is not None
            and not candidates.empty
            and not extract.exists()
            and has_uncached_origins(origin_cache / "origins.sqlite3", starts)
        ):
            extracts[slug] = (bounds, extract)
    if extracts:
        with StageTimer("france", "fr3.osm_extract", rows_in=len(extracts)):
            extract_osm(pbf, extracts, cache / "scratch", expected_pbf_sha256=pbf_digest)
    results = []
    for slug, (starts, bounds, candidates, folder, extract, origin_cache) in jobs.items():
        exclusions_path = origin_cache / "gtfs_excluded.json"

        def make_router(
            extract: Path = extract,
            bounds: Bounds | None = bounds,
            exclusions_path: Path = exclusions_path,
        ) -> R5Router | None:
            assert bounds is not None
            excluded: dict[str, list[str]] = {}
            repairs: dict[str, dict[str, int]] = {}
            clip_folder = cache / "gtfs"
            checked: dict[Path, str] = {}
            with StageTimer("france", "fr3.gtfs_clip"):
                gtfs = regional_gtfs(raw, clip_folder, bounds, schedule, checked)
                # Include reports from cached clips and feeds with no remaining trips.
                for source, name in regional_feed_keys(raw, bounds, schedule, checked):
                    report = (clip_folder / name).with_suffix(".excluded.json")
                    if report.is_file():
                        clip_audit = json.loads(report.read_text(encoding="utf-8"))
                        if clip_audit["reasons"]:
                            excluded[source.name] = clip_audit["reasons"]
                        if clip_audit.get("repairs"):
                            repairs[source.name] = clip_audit["repairs"]
            with StageTimer("france", "fr3.gtfs_screen", rows_in=len(gtfs)) as timer:
                gtfs, rejected_feeds = screen_gtfs(
                    gtfs, r5_version=r5_version, r5_jar_sha256=r5_jar_sha256
                )
                timer.rows_out = len(gtfs)
            for name, reasons in rejected_feeds.items():
                excluded.setdefault(name, []).extend(reasons)
            audit: dict[str, list[str] | dict[str, dict[str, int]]] = dict(excluded)
            if repairs:
                audit["repairs"] = repairs
            atomic_json(audit, exclusions_path)
            return R5Router(extract, gtfs) if gtfs else None

        counts = route_batches(
            starts, candidates, day, origin_cache, make_router, chunk_size=chunk_size
        )
        if bounds is not None:
            # Cache-only runs never call make_router, so check the source bytes here too.
            regional_feed_keys(raw, bounds, schedule, {})
        audit_path = folder / exclusions_path.name
        if exclusions_path.is_file() and not audit_path.exists():
            atomic_json(json.loads(exclusions_path.read_text(encoding="utf-8")), audit_path)
        counts = combine_origins(counts, starts)
        result = counts.merge(
            scores, on=["iris_code", "region", "reference_date"], validate="many_to_one"
        )
        if len(result) != len(counts):
            raise ValueError("Incomplete France 2SFCA join")
        # 2SFCA is a Euclidean stop-catchment score and keeps its own sfca_reason.
        # Routing nulls (reason) only apply to the 15/30/45 counts.
        result.attrs["input_fingerprint"] = run_id
        results.append(result)
        atomic_parquet(result, processed / "reach" / slug / "reach_france.parquet")
        summary = summarise_coverage(result)
        logger.info("FR-3 {} coverage: {}", slug, summary)
    if not region:
        national = pd.concat(results, ignore_index=True)
        national.attrs["input_fingerprint"] = run_id
        _write_national_reach(processed, national)


def _write_national_reach(processed: Path, national: pd.DataFrame) -> None:
    # England's reach contract for shared consumers. France keeps routing nulls and reasons.
    shared = national.loc[
        national.dest_type.isin(ENGLAND_DEST_TYPES),
        ["lsoa", "dest_type", *COUNT_COLS, "region", "reason", "reference_date"],
    ].reset_index(drop=True)
    atomic_parquet(national, processed / "reach_france.parquet")
    atomic_parquet(shared, reach_output_path(processed.parent, "france"))


def regional_reach_paths(processed: Path) -> dict[str, Path]:
    return {
        path.parent.name: path
        for path in sorted((processed / "reach").glob("*/reach_france.parquet"))
    }


def _reach_reference_date(frame: pd.DataFrame) -> str | None:
    dates = frame.get("reference_date", pd.Series(dtype=str)).unique()
    if len(dates) != 1 or pd.isna(dates[0]):
        return None
    return str(dates[0]).strip() or None


class ReachSnapshotError(ValueError):
    """Regional checkpoints cannot be treated as one routing snapshot."""


def _regional_reach_snapshot(regional: dict[str, pd.DataFrame]) -> tuple[str, dict[str, str]]:
    reference_date = None
    fingerprints: dict[str, str] = {}
    for slug, frame in regional.items():
        day = _reach_reference_date(frame)
        if day is None or (reference_date is not None and day != reference_date):
            raise ReachSnapshotError(
                f"France regional reach has missing or differing reference_date for {slug}"
            )
        reference_date = day
        fingerprint = frame.attrs.get("input_fingerprint")
        if not isinstance(fingerprint, str) or not fingerprint.strip():
            raise ReachSnapshotError(f"France regional reach lacks a valid input_fingerprint for {slug}")
        fingerprints[slug] = fingerprint
    if len(set(fingerprints.values())) != 1:
        raise ReachSnapshotError(
            "France regional reach has differing input_fingerprint values. "
            "Rebuild the regional checkpoints from one routing input snapshot."
        )
    assert reference_date is not None
    return reference_date, fingerprints


def load_national_reach(
    processed: Path, regional: dict[str, pd.DataFrame],
) -> tuple[pd.DataFrame | None, str | None]:
    """Load national reach only when current regional checkpoints verify its snapshot."""
    snapshot = _regional_reach_snapshot(regional) if regional else None
    path = processed / "reach_france.parquet"
    if not path.is_file():
        if reach_output_path(processed.parent, "france").is_file():
            return None, "France FR-3 access times have no national reach file to verify."
        return None, None
    if snapshot is not None:
        reference_date, fingerprints = snapshot
        candidate = pd.read_parquet(path)
        if "regional_fingerprints" in candidate.attrs:
            try:
                expected = json.loads(candidate.attrs["regional_fingerprints"])
            except (TypeError, ValueError):
                expected = None
        else:
            # In-process national runs record the snapshot once for all their regions.
            expected = dict.fromkeys(
                candidate.get("region", pd.Series(dtype=str)).dropna().unique(),
                candidate.attrs.get("input_fingerprint"),
            )
        if fingerprints == expected and _reach_reference_date(candidate) == reference_date:
            return candidate, None
    return None, "National France reach could not be validated against regional fingerprints and dates."


def assemble_reach(processed: Path) -> None:
    """Publish national reach from all metropolitan regional results."""
    paths = {
        slug: processed / "reach" / slug / "reach_france.parquet"
        for slug in sorted(REGION_NAME_BY_SLUG)
    }
    missing = [slug for slug, path in paths.items() if not path.is_file()]
    if missing:
        raise FileNotFoundError(f"Missing regional reach parquets: {', '.join(missing)}")

    frames: dict[str, pd.DataFrame] = {}
    seen_irises = set()
    for slug, path in paths.items():
        frame = pd.read_parquet(path)
        first = next(iter(frames.values()), None)
        if first is not None and not frame.columns.equals(first.columns):
            raise ValueError(f"Reach columns differ for {slug}")
        if first is not None and not frame.dtypes.equals(first.dtypes):
            raise ValueError(f"Reach dtypes differ for {slug}")
        irises = set(frame["iris_code"])
        overlapping = seen_irises & irises
        if overlapping:
            raise ValueError(f"iris_code appears in two regions: {min(overlapping)} (in {slug})")
        seen_irises.update(irises)
        frames[slug] = frame

    _, regional_fingerprints = _regional_reach_snapshot(frames)
    national = pd.concat(frames.values(), ignore_index=True)
    national.attrs["input_fingerprint"] = hashlib.sha256(
        "".join(sorted(regional_fingerprints.values())).encode()
    ).hexdigest()
    national.attrs["regional_fingerprints"] = json.dumps(regional_fingerprints, sort_keys=True)
    logger.info("FR-3 national assembly null counts: {}", national.isna().sum().to_dict())
    _write_national_reach(processed, national)


def summarise_coverage(result: pd.DataFrame) -> dict:
    """Share of origins with counts, null reasons, and median counts by destination type."""
    first = result.drop_duplicates("iris_code")
    medians = result.groupby("dest_type")[COUNT_COLS].median().to_dict("index")
    return {
        "origins": int(len(first)),
        "routed_pct": round(100 * float(first.reason.isna().mean()), 2),
        "reasons": first.reason.value_counts().to_dict(),
        "median_counts": {
            kind: {col: float(value) if pd.notna(value) else None for col, value in row.items()}
            for kind, row in medians.items()
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", choices=list(REGION_NAME_BY_SLUG))
    stages = parser.add_mutually_exclusive_group()
    stages.add_argument(
        "--supply-only",
        action="store_true",
        help="Refresh IRIS origins, then prepare service date and national 2SFCA",
    )
    stages.add_argument(
        "--gtfs-only", action="store_true", help="Prepare the dated GTFS cuts for --region"
    )
    stages.add_argument(
        "--assemble", action="store_true", help="Assemble national reach from 13 regional parquets"
    )
    parser.add_argument("--chunk-size", type=int, default=REGIONAL_BATCH_SIZE)
    parser.add_argument("-r", "--r5-classpath", help="R5 JAR path or URL, resolved by r5py")
    args = parser.parse_args()
    raw, processed = data_dir() / "raw/france", data_dir() / "processed/france"
    if args.assemble:
        if args.region:
            parser.error("--assemble cannot be used with --region")
        assemble_reach(processed)
        return
    with run_timings("france"):
        if args.supply_only:
            with StageTimer("france", "fr3.origins"):
                write_processed_origins(raw, processed)
        origins = load_origins(processed)
        if args.supply_only:
            prepare_supply(raw, processed, origins)
        elif args.gtfs_only:
            if not args.region:
                parser.error("--gtfs-only requires --region")
            cache = processed / "fr3_cache"
            schedule = _load_supply_schedule(cache)
            bounds = routing_bounds(origins.loc[origins.region.eq(args.region)])
            with StageTimer("france", "fr3.gtfs_clip") as timer:
                timer.rows_out = len(regional_gtfs(raw, cache / "gtfs", bounds, schedule))
        else:
            with StageTimer("france", "fr3.reach"):
                run_reach(raw, processed, origins, args.region, args.chunk_size)


if __name__ == "__main__":
    main()
