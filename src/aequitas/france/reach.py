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
``... --region ile-de-france`` per region, then once without ``--region`` to
assemble ``reach_france.parquet`` (all five destination types) and England's
``france/access_times.parquet`` contract (jobs, gp, school) from checkpoints.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import os
from collections.abc import Callable
from datetime import datetime, timedelta
from glob import glob
from importlib.metadata import version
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
    clip_destinations,
    counts_from_travel_times,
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
GTFS_CLIP_VERSION = 4
OSM_CUT_VERSION = 3
MOTOR_ONLY_HIGHWAYS = frozenset({"motorway", "motorway_link"})
CLOSED_ACCESS = frozenset({"private", "no"})
FOOT_ALLOWED = frozenset({"yes", "designated", "permissive"})


def _table(
    feed: ZipFile, members: dict[str, str], name: str, columns: list[str] | Callable[[str], bool]
) -> pd.DataFrame:
    with feed.open(members[name]) as stream:
        return pd.read_csv(stream, usecols=columns, dtype=str, keep_default_na=False)


def _keyed(frame: pd.DataFrame, key: str, name: str) -> pd.DataFrame:
    """Drop blank keys and exact repeats. Conflicting repeats make the feed unusable."""
    frame = frame.loc[frame[key].str.strip().ne("")].drop_duplicates()
    if frame[key].duplicated().any():
        raise ValueError(f"conflicting duplicate {key} in {name}")
    return frame


def _services(feed: ZipFile, members: dict[str, str]) -> pd.DataFrame:
    routes = _table(
        feed,
        members,
        "routes.txt",
        lambda c: c in {"route_id", "route_type", "route_short_name", "route_long_name"},
    )
    routes = routes.loc[pd.to_numeric(routes.route_type, errors="coerce").isin(ALL_PT_ROUTE_TYPES)]
    trips = _table(feed, members, "trips.txt", ["trip_id", "route_id", "service_id"])
    trips = _keyed(trips, "trip_id", "trips.txt")
    return trips.merge(
        _keyed(routes, "route_id", "routes.txt"), on="route_id", validate="many_to_one"
    )


def _schedule(feed: ZipFile) -> dict[str, str]:
    return {Path(n).name.lower(): n for n in feed.namelist() if not n.startswith("__MACOSX/")}


def _calendar_index(raw: Path) -> tuple[str, dict]:
    """Pin local catalog resources and use the shared national weekday selection."""
    import duckdb

    catalog = json.loads((raw / "nap_gtfs_catalog.json").read_text())
    info = {str(i["resource_id"]): i for i in catalog}
    dates, records, seen = {}, {}, {}
    for path in sorted((raw / "nap_gtfs").glob("*.zip")):
        detail = info.get(path.stem, {})
        row = records[path.name] = {"url": detail.get("url"), "sha256": sha256(path)}
        if not detail or detail.get("is_available") is False:
            row["reason"] = "outside_current_available_catalog"
            continue
        # IDFM and TCL also distribute modified copies of the same service.
        if path.stem in {"84305", "84306", "81943"}:
            row["reason"] = "modified_copy_of_publisher_timetable"
            continue
        try:
            with ZipFile(path) as feed:
                members = _schedule(feed)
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
                trips = _services(feed, members)
                _keyed(
                    _table(feed, members, "stops.txt", ["stop_lat", "stop_lon", "stop_id"]),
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
    day = calendar.choose_national_reference_dates(dates.values())["weekday"]
    if day is None:
        raise ValueError("No active French reference weekday in NAP feeds")
    for name, counts in dates.items():
        if pd.Timestamp(day) not in counts.index:
            records[name]["reason"] = "inactive_on_shared_reference_weekday"
    return day, records


def _events(path: Path, day: str, target: Path) -> None:
    """Bound memory by aggregating each chunk before merging within a feed."""
    with ZipFile(path) as feed:
        members = _schedule(feed)
        trips = _services(feed, members)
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
            _table(feed, members, "stops.txt", ["stop_lat", "stop_lon", "stop_id"]),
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
            members["stop_times.txt"],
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
            target = cache / "events-v1" / day / (row["sha256"] + ".parquet")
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
            "weekday": day,
            "origins_sha256": sha256(processed / "iris_table.parquet"),
            "origin_points_sha256": _origin_points_sha(processed),
            "feeds": records,
        }
        scores.attrs["snapshot"] = hashlib.sha256(
            json.dumps(snapshot, sort_keys=True).encode()
        ).hexdigest()
        atomic_parquet(scores, processed / "iris_2sfca.parquet")
        atomic_json(snapshot, cache / "schedule.json")
    return snapshot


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


def _origin_points_sha(processed: Path) -> str | None:
    path = processed / ORIGINS_FILE
    return sha256(path) if path.is_file() else None


def load_origin_points(processed: Path, origins: pd.DataFrame) -> pd.DataFrame:
    """One routing row per IRIS origin, keyed ``<iris_code>#<rank>`` in ``iris_code``.

    ``parent_iris`` holds the IRIS code and ``weight`` the piece's population share among
    the chosen pieces. Rank 0 must equal the IRIS origin, so a stale list cannot route.
    Without the processed list each IRIS routes from its single origin.
    """
    path = processed / ORIGINS_FILE
    if not path.is_file():
        logger.warning("No {}: routing one origin per IRIS", path)
        table = origins[["iris_code", "lat", "lon"]].assign(origin_rank=0, weight=1.0)
    else:
        table = pd.read_parquet(path, columns=["iris_code", "origin_rank", "lat", "lon", "weight"])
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
    return table.assign(
        parent_iris=table.iris_code,
        iris_code=table.iris_code + "#" + table.origin_rank.astype(int).astype(str),
    )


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


def clip_gtfs(source: Path, bounds: Bounds, target: Path, day: str | None = None) -> bool:
    """Preserve clocks, stop sequence, calendars and frequency windows in the buffered box."""
    from zipfile import ZIP_DEFLATED

    with ZipFile(source) as feed, TemporaryDirectory(dir=target.parent) as temp:
        members = _schedule(feed)

        def read(name: str) -> pd.DataFrame:
            with feed.open(members[name]) as stream:
                return pd.read_csv(stream, dtype=str, keep_default_na=False)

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
        trips = trips.loc[trips.route_id.isin(routes.route_id)].drop(
            columns=["shape_id"], errors="ignore"
        )
        if day is not None:
            flags = calendar.load_trip_flags(
                feed, trips, country="france", national_dates={"weekday": day}
            )
            if flags.attrs[calendar.REFERENCE_DATES][source.name]["weekday"] != day:
                return False
            trips = trips.loc[trips.trip_id.isin(flags.index[flags.weekday])]
        trip_ids, stop_ids = set(trips.trip_id), set(stops_inside.stop_id)
        counts = pd.Series(dtype="int64")
        with feed.open(members["stop_times.txt"]) as stream:
            for chunk in pd.read_csv(
                stream,
                usecols=["trip_id", "stop_id"],
                dtype=str,
                keep_default_na=False,
                chunksize=150_000,
            ):
                inside = chunk.loc[chunk.stop_id.isin(stop_ids) & chunk.trip_id.isin(trip_ids)]
                counts = counts.add(inside.trip_id.value_counts(), fill_value=0)
        trips = trips.loc[trips.trip_id.isin(counts.index[counts >= 2])]
        if trips.empty:
            return False
        trip_ids = set(trips.trip_id)
        routes = routes.loc[routes.route_id.isin(trips.route_id)]
        staged = Path(temp) / source.name
        with ZipFile(staged, "w", compression=ZIP_DEFLATED, compresslevel=1) as output:
            frames = {
                "trips.txt": trips.drop_duplicates("trip_id"),
                "routes.txt": routes.drop_duplicates("route_id"),
                "agency.txt": read("agency.txt"),
            }
            for name in ("calendar.txt", "calendar_dates.txt", "frequencies.txt"):
                if name in members:
                    frame = read(name)
                    key = "trip_id" if name == "frequencies.txt" else "service_id"
                    frames[name] = frame.loc[frame[key].isin(trips[key])]
            if "feed_info.txt" in members:
                frames["feed_info.txt"] = read("feed_info.txt").assign(feed_id=source.stem)
            # frequencies.txt start/end refer to the departure at the original first
            # stop. Preserve the entire template for frequency trips crossing the box.
            frequency_trips = (
                set(frames["frequencies.txt"].trip_id) if "frequencies.txt" in frames else set()
            )
            used = set()
            with (
                feed.open(members["stop_times.txt"]) as times,
                output.open("stop_times.txt", "w", force_zip64=True) as stream,
            ):
                header = True
                for chunk in pd.read_csv(
                    times, dtype=str, keep_default_na=False, chunksize=150_000
                ):
                    keep = chunk.trip_id.isin(trip_ids) & (
                        chunk.stop_id.isin(stop_ids) | chunk.trip_id.isin(frequency_trips)
                    )
                    retained = chunk.loc[keep]
                    retained.to_csv(stream, header=header, index=False)
                    used.update(retained.stop_id.unique())
                    header = False
            if "parent_station" in stops:
                used.update(stops.loc[stops.stop_id.isin(used), "parent_station"])
            frames["stops.txt"] = stops.loc[stops.stop_id.isin(used)]
            if "transfers.txt" in members:
                transfers = read("transfers.txt")
                for prefix in ("from", "to"):
                    for field, allowed in (
                        ("stop_id", used),
                        ("route_id", set(routes.route_id)),
                        ("trip_id", trip_ids),
                    ):
                        col = f"{prefix}_{field}"
                        if col in transfers:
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


def extract_osm(pbf: Path, jobs: dict[str, tuple[Bounds, Path]], scratch: Path) -> None:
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
    with TemporaryDirectory(dir=scratch) as temp:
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
        for slug, (_, target) in pending.items():
            if not kept[slug]:
                raise ValueError(f"No OSM ways inside the {slug} routing box")
            logger.info("OSM extract {}: {} ways", slug, kept[slug])
            target.parent.mkdir(parents=True, exist_ok=True)
            staged[slug].replace(target)


def regional_gtfs(raw: Path, folder: Path, bounds: Bounds, schedule: dict) -> list[Path]:
    """r5py's working-copy cache keys files by basename across all networks."""
    folder.mkdir(parents=True, exist_ok=True)
    gtfs = []
    west, south, east, north = bounds
    for name, row in schedule["feeds"].items():
        if "bounds" not in row:
            continue
        w, s, e, n = row["bounds"]
        if e < west or w > east or n < south or s > north:
            continue
        path = raw / "nap_gtfs" / name
        if sha256(path) != row["sha256"]:
            raise ValueError(f"Changed GTFS {name}. Re-run --supply-only.")
        clip_key = hashlib.sha256(
            json.dumps([row["sha256"], schedule["weekday"], bounds, GTFS_CLIP_VERSION]).encode()
        ).hexdigest()
        target = folder / f"fr3-{path.stem}-{clip_key}.zip"
        if target.exists() or clip_gtfs(path, bounds, target, schedule["weekday"]):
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


def screen_gtfs(
    paths: list[Path], check: Callable[[Path], list[str]] = gtfs_lib_errors
) -> tuple[list[Path], dict[str, list[str]]]:
    """Keep feeds R5 loads cleanly. One bad feed would otherwise abort the whole region.

    Results are cached next to each content-keyed cut. Excluded feeds lose their
    service from the network, so counts can only be lower, never invented.
    """
    kept, excluded = [], {}
    for path in paths:
        sidecar = path.with_name(path.name + ".r5check.json")
        if sidecar.exists():
            errors = json.loads(sidecar.read_text())["errors"]
        else:
            errors = list(check(path))
            atomic_json({"errors": errors}, sidecar)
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


class R5Router:
    """England's request in one JVM: one TravelTimeComputer per origin, on threads."""

    def __init__(self, pbf: Path, gtfs: list[Path]) -> None:
        use_java21()
        import r5py

        self.network = r5py.TransportNetwork(str(pbf), [str(path) for path in gtfs])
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
            departure=datetime.fromisoformat(day + "T08:00"),
            transport_modes=[self.r5.TransportMode.TRANSIT, self.r5.TransportMode.WALK],
            max_time=timedelta(minutes=45),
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


def route_chunk(
    origins: pd.DataFrame,
    points: pd.DataFrame,
    router: Router | None,
    day: str,
    *,
    minute_matrix: MinuteMatrix | None = None,
) -> pd.DataFrame:
    """Require complete R5 output before interpreting an unreachable OD as zero."""
    located = origins.loc[metropolitan(origins)]
    routable = located.iloc[:0]
    reason = pd.Series("missing_or_invalid_origin", index=origins.iris_code, dtype="string")
    if router is None:
        reason.loc[located.iris_code] = "no_active_regional_timetable"
    elif not located.empty:
        routable = located.loc[router.routable(located)]
        reason.loc[located.iris_code] = "no_walk_link_to_network"
    reason.loc[routable.iris_code] = pd.NA
    minutes = None
    matrix = pd.DataFrame(columns=["from_id", "to_id", "travel_time", "dest_type"])
    if not routable.empty and not points.empty and minute_matrix is not None:
        # The NumPy count has no OD keys, so reject duplicates before it counts both rows.
        if points.dest_id.duplicated().any():
            raise ValueError("Incomplete or duplicate R5 OD results")
        minutes = minute_matrix(routable)
        if minutes.shape != (len(routable), len(points)):
            raise ValueError("Incomplete R5 OD results")
    elif not routable.empty and not points.empty:
        matrix = pd.DataFrame(router.matrix(routable, points, day))
        if (
            len(matrix) != len(routable) * len(points)
            or not matrix.from_id.isin(routable.iris_code).all()
            or not matrix.to_id.isin(points.dest_id).all()
            or matrix.duplicated(["from_id", "to_id"]).any()
        ):
            raise ValueError("Incomplete or duplicate R5 OD results")
        matrix = matrix.merge(
            points[["dest_id", "dest_type"]],
            left_on="to_id",
            right_on="dest_id",
            how="left",
            validate="many_to_one",
        )
    result = []
    for kind in DEST_TYPES:
        if minutes is None:
            counts = counts_from_travel_times(
                matrix.loc[matrix.dest_type.eq(kind)], origins.iris_code.tolist()
            )
        else:
            values = minutes[:, points.dest_type.eq(kind).to_numpy(dtype=bool)]
            counts = (
                pd.DataFrame(
                    {f"t_{t}": ((values >= 0) & (values <= t)).sum(axis=1) for t in CUTOFFS_MIN},
                    index=routable.iris_code,
                )
                .reindex(origins.iris_code)
                .rename_axis("lsoa")
                .reset_index()
            )
        counts["reason"] = counts.lsoa.map(reason)
        counts[COUNT_COLS] = counts[COUNT_COLS].astype("Int64").mask(counts.reason.notna(), axis=0)
        result.append(counts.assign(dest_type=kind))
    frame = pd.concat(result, ignore_index=True)
    frame["iris_code"] = frame.lsoa
    frame["region"] = frame.lsoa.map(origins.set_index("iris_code").region)
    frame["reference_date"] = day
    return frame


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


def batch_plan(
    origins: pd.DataFrame, n_points: int, folder: Path, chunk_size: int = REGIONAL_BATCH_SIZE
) -> list[tuple[pd.DataFrame, Path]]:
    """Sorted origin chunks and their checkpoint paths. Names hash the chunk's IRIS codes."""
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    origins = origins.sort_values("iris_code")
    # Bound the numeric OD matrix independently of the regional point-set linkage.
    step = min(chunk_size, max(1, MAX_OD_PAIRS // max(1, n_points)))
    plan = []
    for start in range(0, len(origins), step):
        chunk = origins.iloc[start : start + step]
        token = hashlib.sha256(json.dumps(chunk.iris_code.tolist()).encode()).hexdigest()
        plan.append((chunk, folder / f"{token}.parquet"))
    return plan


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
    """Atomically checkpoint only reduced counts. Directory is input-fingerprinted by caller."""
    plan = batch_plan(origins, len(points), folder, chunk_size)
    folder.mkdir(parents=True, exist_ok=True)
    pieces, router, done = [], None, 0
    network_loaded = False
    minute_matrix = None
    for chunk, path in plan:
        ids = chunk.iris_code.tolist()
        done += len(chunk)
        if path.exists():
            frame = pd.read_parquet(path)
            _validate_chunk(frame, ids, day)
        else:
            if not network_loaded and metropolitan(chunk).any():
                with StageTimer("france", "fr3.r5_network"):
                    router = make_router()
                network_loaded = True
            with StageTimer("france", "fr3.r5_batch", rows_in=len(chunk)) as timer:
                if minute_matrix is None and not legacy_matrix and not points.empty:
                    prepare = getattr(router, "prepare_matrix", None)
                    if prepare is not None:
                        minute_matrix = prepare(points, day)
                frame = route_chunk(chunk, points, router, day, minute_matrix=minute_matrix)
                _validate_chunk(frame, ids, day)
                atomic_parquet(frame, path)
                timer.rows_out = len(frame)
            logger.info(
                "{} {}/{} origins; {:.2f}s/origin",
                chunk.region.iloc[0],
                done,
                len(origins),
                timer.wall_s / len(chunk),
            )
        pieces.append(frame)
    return pd.concat(pieces, ignore_index=True)


def run_reach(
    raw: Path,
    processed: Path,
    origins: pd.DataFrame,
    region: str | None = None,
    chunk_size: int = REGIONAL_BATCH_SIZE,
) -> None:
    pbf = raw / "france-latest.osm.pbf"
    destinations = [processed / f"destinations_{kind}.parquet" for kind in DEST_TYPES]
    required = [pbf, *destinations]
    missing = [str(p) for p in required if not p.is_file()]
    if missing:
        raise FileNotFoundError("Missing French routing inputs: " + ", ".join(missing))
    cache = processed / "fr3_cache"
    schedule = json.loads((cache / "schedule.json").read_text())
    day = schedule["weekday"]
    scores = pd.read_parquet(processed / "iris_2sfca.parquet")
    schedule_id = hashlib.sha256(json.dumps(schedule, sort_keys=True).encode()).hexdigest()
    if (
        scores.attrs.get("snapshot") != schedule_id
        or sha256(processed / "iris_table.parquet") != schedule["origins_sha256"]
        or _origin_points_sha(processed) != schedule.get("origin_points_sha256")
    ):
        raise ValueError("Origin or schedule snapshot changed. Re-run --supply-only.")
    digests = [sha256(p) for p in required]
    identity = digests + [
        schedule_id,
        version("r5py"),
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
    all_starts = load_origin_points(processed, origins)
    jobs, extracts = {}, {}
    for slug in regions:
        subset = origins.loc[origins.region.eq(slug)]
        starts = all_starts.loc[all_starts.parent_iris.isin(subset.iris_code)]
        # Boxes and destination clips follow the IRIS origins; extra origins lie in the same IRIS.
        located = subset.loc[metropolitan(subset)]
        bounds = routing_bounds(located) if not located.empty else None
        # England's clip: origin bbox plus BUFFER_KM, inclusive edges.
        candidates = clip_destinations(points, located, BUFFER_KM)
        folder = cache / run_id / slug
        # The walk network depends only on the PBF and the box, so counts reruns reuse it.
        # r5py caches networks by file basename, so the name carries the content key.
        cut_key = hashlib.sha256(
            json.dumps([digests[0], bounds, OSM_WAY_KEYS, OSM_CUT_VERSION]).encode()
        ).hexdigest()
        extract = cache / "osm" / f"fr3-{slug}-{cut_key}.osm.pbf"
        jobs[slug] = (starts, bounds, candidates, folder, extract)
        if bounds is not None and not all(
            path.exists()
            for _, path in batch_plan(starts, len(candidates), folder / "counts", chunk_size)
        ):
            extracts[slug] = (bounds, extract)
    if extracts:
        with StageTimer("france", "fr3.osm_extract", rows_in=len(extracts)):
            extract_osm(pbf, extracts, cache / "scratch")
    results = []
    for slug, (starts, bounds, candidates, folder, extract) in jobs.items():

        def make_router(
            extract: Path = extract, bounds: Bounds | None = bounds, folder: Path = folder
        ) -> R5Router | None:
            assert bounds is not None
            with StageTimer("france", "fr3.gtfs_clip"):
                gtfs = regional_gtfs(raw, cache / "gtfs", bounds, schedule)
            with StageTimer("france", "fr3.gtfs_screen", rows_in=len(gtfs)) as timer:
                gtfs, excluded = screen_gtfs(gtfs)
                timer.rows_out = len(gtfs)
            atomic_json(excluded, folder / "gtfs_excluded.json")
            return R5Router(extract, gtfs) if gtfs else None

        counts = route_batches(
            starts, candidates, day, folder / "counts", make_router, chunk_size=chunk_size
        )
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
        atomic_parquet(national, processed / "reach_france.parquet")
        # England's reach contract (columns, dest types, path) for shared consumers.
        # Unlike England, unroutable origins keep null counts with a reason.
        shared = national.loc[
            national.dest_type.isin(ENGLAND_DEST_TYPES),
            ["lsoa", "dest_type", *COUNT_COLS, "region", "reason", "reference_date"],
        ].reset_index(drop=True)
        atomic_parquet(shared, reach_output_path(processed.parent, "france"))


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
    parser.add_argument("--chunk-size", type=int, default=REGIONAL_BATCH_SIZE)
    args = parser.parse_args()
    raw, processed = data_dir() / "raw/france", data_dir() / "processed/france"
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
            schedule = json.loads((cache / "schedule.json").read_text())
            bounds = routing_bounds(origins.loc[origins.region.eq(args.region)])
            with StageTimer("france", "fr3.gtfs_clip") as timer:
                timer.rows_out = len(regional_gtfs(raw, cache / "gtfs", bounds, schedule))
        else:
            with StageTimer("france", "fr3.reach"):
                run_reach(raw, processed, origins, args.region, args.chunk_size)


if __name__ == "__main__":
    main()
