"""Join NAP stops to IRIS; 400 m; evening; Sunday; F-EDI; INSEE density.

Also the feed-level rules every NAP count shares: which feeds are in the
dated local inputs, the national reference dates, and the cross-feed trip
de-duplication (``deduplicate_trips``).
"""

from __future__ import annotations

import math
import os
import platform
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from functools import cache
from hashlib import sha256
from importlib.metadata import version
from json import dumps
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns
from zipfile import ZipFile

import numpy as np
import pandas as pd
from loguru import logger

from aequitas.core.gtfs_calendar import DAY_TYPES as CALENDAR_DAY_TYPES
from aequitas.core.gtfs_calendar import (
    NATIONAL_REFERENCE_DATES,
    REFERENCE_DATE_REASONS,
    REFERENCE_DATES,
    _gtfs_seconds,
    choose_national_reference_dates,
    eligible_trip_counts,
    load_trip_flags,
    mask_unavailable_service,
    read_frequencies,
    reference_date_overrides,
    reference_provenance,
    stop_visit_store,
    unavailable_day_types,
)
from aequitas.core.gtfs_tables import FeedTables
from aequitas.france.constants import (
    ALL_PT_ROUTE_TYPES,
    BUS_ROUTE_TYPES,
    CARPOOL_REASON,
    CARPOOL_ROUTE_TYPE,
    EVENING_START_MIN,
    IRIS_TABLE_FILE,
    LAMBERT93,
    URBAN_DENSITY_MAX,
    in_fr_bbox,
)
from aequitas.france.destinations import atomic_parquet
from aequitas.france.feed_selection import FeedSelection, select_nap_feeds
from aequitas.france.gtfs_repair import ScheduleFeed, carpool_routes, scheduled_stop_times
from aequitas.france.nap_harvest import MANIFEST_NAME as MANIFEST_NAME
from aequitas.france.nap_harvest import sha256_file

WALK_M = 400.0
DAY_TYPES = ("weekday", "saturday", "sunday")
SERVICE_COLUMNS = ("weekday", "evening", "sunday", "weekday_fallback", "saturday")
# Earliest and latest weekday departure at a stop, minutes after midnight (GTFS times past 24:00
# stay above 1440). England b2: first_service_min / last_service_min, min / max over stops.
TIME_COLUMNS = ("first_dep_min", "last_dep_min")
# Two trips are the same service when mode, origin cell, destination cell and first
# departure minute agree. 3 decimals of lat/lon ≈ 110 m: coarse enough that two
# publishers' stop coordinates for the same stop land in one cell, fine enough to
# keep different stops apart. A trip missing any key is never matched (kept).
DEDUP_COORD_DECIMALS = 3
# Coordinates are first rounded to 6 decimals (about 0.1 m) to drop float noise, so a
# feed's 5.7785 and another's 5.7785000434 land in the same 3-decimal cell.
DEDUP_NOISE_DECIMALS = 6
_FINGERPRINT_COLUMNS = ("route_type", "first_lat", "first_lon", "last_lat", "last_lon", "first_dep_min")
# Per feed and day type: the feed's own date when it is not the national one (per-feed date map
# for reach.py, which must apply the same rule).
FALLBACK_FEEDS = "gtfs_fallback_feeds"
# Stops a feed serves before cross-feed trip de-dup: the stop-owner rank (FR-2 §2).
SERVED_STOPS = "served_stops_pre_dedup"
EXPIRED_WEEKDAY_REASON = "calendar_ends_before_shared_reference_weekday"
# Arrondissements are not in the INSEE density grid: the parent commune's level applies.
ARRONDISSEMENT_PARENT = {
    **{f"751{n:02d}": "75056" for n in range(1, 21)},
    **{f"6938{n}": "69123" for n in range(1, 10)},
    **{f"132{n:02d}": "13055" for n in range(1, 17)},
}


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def clip_fr_stops(stops: pd.DataFrame) -> pd.DataFrame:
    lat = pd.to_numeric(stops["stop_lat"], errors="coerce")
    lon = pd.to_numeric(stops["stop_lon"], errors="coerce")
    keep = []
    for la, lo in zip(lat.tolist(), lon.tolist(), strict=True):
        if la is None or lo is None or (isinstance(la, float) and math.isnan(la)):
            keep.append(False)
            continue
        keep.append(in_fr_bbox(float(la), float(lo)))
    out = stops.loc[np.asarray(keep)].copy()
    out["stop_lat"] = pd.to_numeric(out["stop_lat"], errors="coerce")
    out["stop_lon"] = pd.to_numeric(out["stop_lon"], errors="coerce")
    logger.info("FR stops: {} / {} (DOM / out-of-bbox dropped)", len(out), len(stops))
    return out


def _l93_xy(lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    try:
        from pyproj import Transformer

        t = Transformer.from_crs("EPSG:4326", LAMBERT93, always_xy=True)
        x, y = t.transform(lon, lat)
        return np.column_stack([np.asarray(x), np.asarray(y)])
    except Exception:  # noqa: BLE001
        mean_lat = float(np.nanmean(lat)) if len(lat) else 46.5
        kx = 111_320.0 * math.cos(math.radians(mean_lat))
        return np.column_stack([np.asarray(lon) * kx, np.asarray(lat) * 110_540.0])


def _nap_trips(zf: ZipFile, name: str) -> pd.DataFrame:
    with zf.open(name) as fh:
        return pd.read_csv(
            fh, dtype=str, keep_default_na=False, usecols=["trip_id", "route_id", "service_id"],
        )


_CALENDAR_COLUMNS = {
    "calendar.txt": {"service_id", "start_date", "end_date", "monday", "tuesday", "wednesday",
                     "thursday", "friday", "saturday", "sunday"},
    "calendar_dates.txt": {"service_id", "date", "exception_type"},
}


@contextmanager
def calendar_view(
    zf: ZipFile, *, ignored: Collection[str] = ()
) -> Iterator[tuple[ZipFile, list[str]]]:
    """``zf`` itself, or a calendar-only copy without the unusable calendar tables.

    ``core.gtfs_calendar`` needs the exact GTFS columns. A few publishers ship an empty
    ``calendar_dates.txt`` with no header, or a ``calendar.txt`` without ``end_date``; one such
    file used to make the whole feed unreadable. The unusable table is ignored (its rows
    cannot be interpreted); the other calendar table still drives service. The ignored
    table names are yielded so the caller can record them. The caller can also supply
    tables it rejected during validation. ``frequencies.txt`` is copied across.
    """
    names = {Path(n).name.lower(): n for n in zf.namelist()}
    unusable: list[str] = []
    for table, required in _CALENDAR_COLUMNS.items():
        if table not in names:
            continue
        if table in ignored:
            unusable.append(table)
            continue
        try:
            with zf.open(names[table]) as fh:
                header = set(pd.read_csv(
                    fh, nrows=0, dtype=str, keep_default_na=False, encoding="utf-8-sig",
                ).columns)
        except (pd.errors.EmptyDataError, pd.errors.ParserError):
            header = set()
        if not required <= header:
            unusable.append(table)
    if not unusable:
        yield zf, []
        return
    logger.warning("{}: ignoring unusable calendar tables: {}", Path(str(zf.filename)).name, unusable)
    with TemporaryDirectory() as folder:
        view = Path(folder) / Path(str(zf.filename)).name
        with ZipFile(view, "w") as out:
            for table in (*_CALENDAR_COLUMNS, "frequencies.txt"):
                if table in names and table not in unusable:
                    out.writestr(table, zf.read(names[table]))
        with ZipFile(view) as safe:
            yield safe, unusable


def route_types_for(mode: str) -> frozenset[int]:
    """Route types of a mode set: ``bus`` or ``all`` public transport."""
    return frozenset(BUS_ROUTE_TYPES if mode == "bus" else ALL_PT_ROUTE_TYPES)


CARPOOL_TRIPS_REASON = (
    "no_carpool_mode: France counts bus and all public transport only; a carpool line's "
    "published departures are offers to match private drivers, not vehicle trips"
)
CARPOOL_TABLE_COLUMNS = (
    "feed", "route_id", "published_route_type", "evidence_field", "mode", "reason",
    "feed_reason", "weekday_trips", "weekday_trips_reason",
)


def carpool_route_table(records: Mapping[str, Mapping]) -> pd.DataFrame:
    """One row per carpool route excluded from bus and all-mode counts (FR-07b).

    Built from the feed selection records (``FeedSelection.records``): each feed's repair audit
    lists its carpool routes with the published route_type and the evidence field. The carpool
    mode's own trips per day are null with a reason, because no France mode carries them.
    """
    rows = []
    for name, record in sorted(records.items()):
        audit = (record.get("repairs") or {}).get("carpool_routes")
        if not audit:
            continue
        for route_id, route_type, field in audit["routes"]:
            rows.append({
                "feed": Path(name).stem, "route_id": route_id, "published_route_type": route_type,
                "evidence_field": field, "mode": "carpool", "reason": CARPOOL_REASON,
                "feed_reason": record.get("reason"), "weekday_trips": None,
                "weekday_trips_reason": CARPOOL_TRIPS_REASON,
            })
    out = pd.DataFrame(rows, columns=list(CARPOOL_TABLE_COLUMNS))
    out["weekday_trips"] = out["weekday_trips"].astype("Int64")
    return out


_CARPOOL_ROUTE_FIELDS = {"route_id", "route_type", "route_desc", "agency_id"}


def _nap_reference_counts(zip_path: Path, mode: str = "all") -> pd.Series:
    """Calendar totals by mode for weekend date selection, without reading stop times."""
    try:
        with ZipFile(zip_path) as zf:
            names = {Path(n).name.lower(): n for n in zf.namelist()}
            if {"stops.txt", "routes.txt", "trips.txt", "stop_times.txt"}.issubset(names):
                with zf.open(names["routes.txt"]) as fh:
                    routes = pd.read_csv(
                        fh, dtype=str, keep_default_na=False,
                        usecols=lambda c: c in _CARPOOL_ROUTE_FIELDS,
                    )
                agency = pd.DataFrame()
                if "agency.txt" in names:
                    with zf.open(names["agency.txt"]) as fh:
                        agency = pd.read_csv(
                            fh, dtype=str, keep_default_na=False, encoding="utf-8-sig",
                            usecols=lambda c: c in {"agency_id", "agency_name"},
                        )
                # Same carpool rule as the repaired read view (FR-07b).
                carpool = carpool_routes(routes, agency).index
                routes.loc[carpool, "route_type"] = str(CARPOOL_ROUTE_TYPE)
                route_types = pd.to_numeric(routes["route_type"], errors="coerce")
                pt_routes = routes.loc[
                    route_types.isin(route_types_for(mode)) & routes["route_id"].ne(""), "route_id",
                ]
                trips = _nap_trips(zf, names["trips.txt"])
                pt_trips = trips.loc[trips["route_id"].isin(pt_routes)]
                with calendar_view(zf) as (cal, _ignored):
                    return eligible_trip_counts(cal, pt_trips, country="france")
    except Exception as exc:  # noqa: BLE001
        logger.warning("GTFS calendar unreadable {}: {}", zip_path.name, exc)
    return pd.Series(dtype="int64")


def select_feed_zips(gtfs_dir: Path) -> list[Path]:
    """Return the local ZIPs admitted by the shared France calendar selection."""
    return list(select_nap_feeds(gtfs_dir).paths)


@cache
def nap_cache_version() -> str:
    """Fingerprint the code and libraries that interpret NAP inputs."""
    root = Path(__file__).resolve().parents[1]
    sources = (
        "france/process.py",
        "france/network.py",
        "france/feed_selection.py",
        "france/gtfs_repair.py",
        "france/constants.py",
        "core/gtfs_calendar.py",
        "core/gtfs_tables.py",
        "processing/route_geometry.py",
    )
    dependencies = ("pandas", "pyarrow", "duckdb", "numpy", "scipy", "pyproj")
    token = [
        platform.python_implementation(),
        platform.python_version(),
        *(sha256_file(root / source) for source in sources),
        *(version(package) for package in dependencies),
    ]
    return sha256(dumps(token).encode()).hexdigest()


_FEED_SHA256: dict[tuple, str] = {}
# A file changed this close to its hashing is not memoised: on a coarse filesystem clock
# a second rewrite could keep the same change time (git's "racy" timestamp rule).
_RACY_NS = 2_000_000_000


def feed_sha256(path: Path) -> str:
    """SHA-256 of a feed zip, hashed once per process while the file is unchanged.

    The memo key includes the inode and the change time, which every write updates
    and which ``os.utime`` cannot set back, so an in-place rewrite is always rehashed.
    """
    st = path.stat()
    key = (str(path.resolve()), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    digest = _FEED_SHA256.get(key)
    if digest is None:
        started = time_ns()
        digest = sha256_file(path)
        if st.st_ctime_ns < started - _RACY_NS:
            _FEED_SHA256[key] = digest
    return digest


def mark_cache_used(path: Path) -> None:
    """Refresh a cache entry's mtime on a hit so eviction keeps it."""
    try:
        os.utime(path)
    except OSError as exc:
        logger.debug("Cache entry {} not marked as used: {}", path, exc)


def _counts_cached(zip_path: Path, cache_dir: Path | None, mode: str = "all") -> pd.Series:
    cache = None
    if cache_dir is not None:
        token = f"{nap_cache_version()}:{mode}:{zip_path.name}:{feed_sha256(zip_path)}"
        cache = Path(cache_dir) / "ref_counts" / f"{sha256(token.encode()).hexdigest()}.parquet"
        if cache.exists():
            mark_cache_used(cache)
            frame = pd.read_parquet(cache)
            dates = pd.DatetimeIndex(frame["date"].array)
            return pd.Series(frame["n"].to_numpy(), index=dates, dtype="int64")
    counts = _nap_reference_counts(zip_path, mode)
    if cache is not None:
        atomic_parquet(pd.DataFrame({"date": counts.index, "n": counts.to_numpy()}), cache)
    return counts


def _counts_job(args: tuple[Path, Path | None, str]) -> pd.Series:
    return _counts_cached(*args)


def national_reference_dates(
    zips: Sequence[Path], *, cache_dir: Path | None = None, workers: int = 1, mode: str = "all",
) -> dict[str, str | None]:
    """Elect the national Saturday and Sunday from the admitted feeds' mode activity."""
    if len(zips) <= 1:
        return dict.fromkeys(DAY_TYPES)
    jobs = [(z, cache_dir, mode) for z in zips]
    if workers > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            counts = list(pool.map(_counts_job, jobs, chunksize=4))
    else:
        counts = [_counts_job(j) for j in jobs]
    weekends = (series[series.index.dayofweek >= 5] for series in counts if not series.empty)
    return choose_national_reference_dates(weekends)


def supply_reference_dates(
    selection: FeedSelection, *, cache_dir: Path | None, workers: int, mode: str,
) -> dict[str, str | None]:
    dates = national_reference_dates(
        selection.paths, cache_dir=cache_dir, workers=workers, mode=mode,
    )
    dates["weekday"] = selection.weekday
    return dates


def _calendar_service_ids(feed: ZipFile) -> pd.Series:
    names = {Path(n).name.lower(): n for n in feed.namelist()}
    ids: list[pd.Series] = []
    for table in _CALENDAR_COLUMNS:
        if table in names:
            with feed.open(names[table]) as fh:
                ids.append(pd.read_csv(
                    fh, dtype=str, keep_default_na=False, encoding="utf-8-sig",
                    usecols=["service_id"],
                )["service_id"])
    return pd.concat(ids).drop_duplicates() if ids else pd.Series(dtype=str)


def expired_weekday_date(feed: ZipFile, trips: pd.DataFrame, weekday: str) -> str | None:
    """Last active weekday-type date of a feed whose calendar ends before the national weekday.

    The whole calendar (every service, every mode) must end before ``weekday``: a feed that
    still runs then, even only another mode, is not expired and keeps a real zero. The date
    is the latest of this mode's own active weekday-type dates; no date is invented.
    """
    services = _calendar_service_ids(feed)
    every_service = pd.DataFrame({"trip_id": services, "service_id": services})
    active = eligible_trip_counts(feed, every_service, country="france")
    if active.empty or active.index.max() >= pd.Timestamp(weekday):
        return None
    counts = eligible_trip_counts(feed, trips, country="france")
    same_type = counts.loc[counts.index.dayofweek.isin(CALENDAR_DAY_TYPES["weekday"])]
    return same_type.index.max().date().isoformat() if not same_type.empty else None


def supply_trip_flags(
    feed: ZipFile, trips: pd.DataFrame, overrides: Mapping[str, str],
    national_dates: Mapping[str, str | None] | None,
) -> pd.DataFrame:
    flags = load_trip_flags(
        feed, trips, country="france", reference_dates=overrides, national_dates=national_dates,
    )
    weekday = national_dates.get("weekday") if national_dates else None
    name = Path(feed.filename).name
    dates = flags.attrs[REFERENCE_DATES][name]
    expired = (
        expired_weekday_date(feed, trips, weekday)
        if weekday and dates["weekday"] != weekday and "weekday" not in overrides else None
    )
    if expired is not None:
        # Expired before the national weekday: count its last same-type date, flagged
        # as a fallback (``fallback_dates``) like a feed's own Sunday. Never zero service.
        flags = load_trip_flags(
            feed, trips, country="france", reference_dates={**overrides, "weekday": expired},
            national_dates={**national_dates, "weekday": None} if national_dates else None,
        )
        flags.attrs[REFERENCE_DATE_REASONS][name]["weekday"] = EXPIRED_WEEKDAY_REASON
    elif weekday and dates["weekday"] != weekday:
        # This mode may have no service that day even though the feed qualified on all modes.
        flags["weekday"] = False
        dates["weekday"] = weekday
        flags.attrs[REFERENCE_DATE_REASONS][Path(feed.filename).name]["weekday"] = (
            "no_service_on_shared_reference_weekday"
        )
    return flags


def _cell(values: pd.Series) -> np.ndarray:
    """Coordinate cell: float noise dropped at 6 decimals, then 3 decimals (about 110 m)."""
    # + 0.0 turns -0.0 into 0.0: they compare equal but hash apart (Greenwich crosses France).
    return (values.round(DEDUP_NOISE_DECIMALS).round(DEDUP_COORD_DECIMALS) + 0.0).to_numpy()


def _fingerprints(trips: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """Hash of (mode, origin cell, destination cell, first departure, last stop time, stop count) per
    trip, and a validity mask.

    The last-stop time and the stop count (when the scan carries them) keep two distinct services
    that share a terminus pair and a first minute (express vs local, short-turn) from folding into
    one. A trip whose last time or count is unknown gets a sentinel: it can only match another
    trip that is unknown the same way, never a fully described one.
    """
    key = pd.DataFrame({
        "route_type": trips["route_type"].to_numpy(),
        "first_lat": _cell(trips["first_lat"]),
        "first_lon": _cell(trips["first_lon"]),
        "last_lat": _cell(trips["last_lat"]),
        "last_lon": _cell(trips["last_lon"]),
        "first_dep_min": trips["first_dep_min"].to_numpy(),
    })
    # A trip whose origin and destination cell coincide (single stop, or a loop) says nothing
    # about which service it is: never matched, so it is counted rather than risk merging two services.
    same_cell = (
        key["first_lat"].eq(key["last_lat"]) & key["first_lon"].eq(key["last_lon"])
    ).to_numpy()
    valid = key.notna().all(axis=1).to_numpy() & ~same_cell
    for col in ("last_dep_min", "n_stops"):  # added after the validity test: unknown is a sentinel, not unmatchable
        if col in trips:
            key[col] = pd.to_numeric(trips[col], errors="coerce").fillna(-1).to_numpy()
    return pd.util.hash_pandas_object(key, index=False).to_numpy(), valid


def off_date_feeds(
    reference_dates: Mapping[str, Mapping[str, str | None]], national: Mapping[str, str | None] | None,
) -> dict[str, set[str]]:
    """Per day type, the feeds counted on their own date instead of the national one (feed stems)."""
    out: dict[str, set[str]] = {day: set() for day in DAY_TYPES}
    for name, dates in reference_dates.items():
        for day in DAY_TYPES:
            own, nat = dates.get(day), (national or {}).get(day)
            if own is not None and nat is not None and own != nat:
                out[day].add(Path(name).stem)
    return out


def deduplicate_trips(
    trips: pd.DataFrame, *, off_date: Mapping[str, set[str]] | None = None,
    days: Sequence[str] = DAY_TYPES,
    weekday_bus: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, dict]:
    """Flag trips that another feed already publishes. Deterministic; nothing is deleted.

    Overlap is real in the NAP: regional aggregates (Oùra, KORRIGO, NA Mobilités,
    IDFM…) re-publish the local AOM feeds, and TER appears in both SNCF and
    regional exports. For every day type separately (weekday / Saturday / Sunday
    reference date) trips are matched across feeds on the fingerprint
    ``(route_type, origin cell, destination cell, first departure minute, last-stop minute,
    stop count)`` (the last two when the scan carries them; see ``_fingerprints``).

    * Feeds are ranked by how many active trips they hold, fewest first, then by
      feed id: the narrower, more local feed keeps its trips and its operator
      names; the aggregate keeps only what the local feeds lack.
    * If a fingerprint occurs ``c_f`` times in ranked feed ``f``, the feed keeps
      ``max(0, c_f - max(c_g for earlier g))`` of them, so the total is the
      largest count any single feed holds: a real double-departure inside one
      feed is never merged, a copy in a second feed is.
    * Within a feed the surplus trips are the first by ``trip_id``.
    * Trips without coordinates or first departure, and trips whose origin and destination
      cell coincide (single stop, loops), are never matched.
    * ``off_date``: feeds counted on their own fallback date for a day type (``off_date_feeds``)
      are not compared with feeds on the national date: they are different days.

    Adds a ``dup_<day>`` flag for each requested day (True = counted elsewhere).
    When supplied, ``weekday_bus`` replaces mixed weekday bus service with
    the already deduplicated bus-scan rows, including their departure weights.
    """
    out = trips.copy()
    fp, valid = _fingerprints(out)
    out["_fp"] = fp
    size = out.groupby("feed").size().rename("n").reset_index()
    size = size.sort_values(["n", "feed"], kind="stable")
    rank = pd.Series(range(len(size)), index=size["feed"].to_numpy())
    out["_rank"] = out["feed"].map(rank).to_numpy()
    is_bus = out["route_type"].isin(BUS_ROUTE_TYPES)
    weekday_rank = None
    if weekday_bus is not None:
        # Keep the mixed scan's feed ranking for non-bus trips and weekends.
        out.loc[is_bus, "weekday"] = False
    elif "weekday" in days and is_bus.any() and not is_bus.all():
        bus_sizes = out.loc[is_bus].groupby("feed").size()
        bus_order = bus_sizes.rename("n").reset_index().sort_values(["n", "feed"], kind="stable")
        bus_rank = pd.Series(range(len(bus_order)), index=bus_order["feed"].to_numpy())
        bus_feeds = out.loc[is_bus, "feed"]
        weekday_rank = out["_rank"].copy()
        weekday_rank.loc[is_bus] = bus_feeds.map(bus_rank)
    report: dict = {
        "method": (
            "cross-feed trip fingerprint (route_type, origin/destination cell at "
            f"{DEDUP_COORD_DECIMALS} decimals after {DEDUP_NOISE_DECIMALS}-decimal noise rounding, "
            "first departure minute, last-stop minute, stop count), "
            "narrower feed first"
        ),
        "unmatchable_trips": int((~valid).sum()),
        "feed_priority_first_5": [str(f) for f in rank.sort_values().index[:5]],
    }
    for day in days:
        col = f"dup_{day}"
        out[col] = False
        active = out[day].to_numpy() & valid
        if off_date and off_date.get(day):
            active = active & ~out["feed"].isin(off_date[day]).to_numpy()
        sub = out.loc[active, ["trip_id", "_fp", "_rank"]].assign(_ix=out.index[active])
        if day == "weekday" and weekday_rank is not None:
            sub["_rank"] = weekday_rank.loc[active].to_numpy()
        cnt = sub.groupby(["_fp", "_rank"]).size().rename("c").reset_index().sort_values(["_fp", "_rank"])
        earlier_max = cnt.groupby("_fp")["c"].cummax().groupby(cnt["_fp"]).shift(fill_value=0)
        cnt["dup_n"] = cnt["c"] - (cnt["c"] - earlier_max).clip(lower=0)
        sub = sub.merge(cnt[["_fp", "_rank", "dup_n"]], on=["_fp", "_rank"], how="left")
        sub = sub.sort_values(["_fp", "_rank", "trip_id"], kind="stable")
        is_dup = sub.groupby(["_fp", "_rank"]).cumcount().to_numpy() < sub["dup_n"].to_numpy()
        out.loc[sub.loc[is_dup, "_ix"].to_numpy(), col] = True
    out = out.drop(columns=["_fp", "_rank"])
    if weekday_bus is not None and not weekday_bus.empty:
        out = pd.concat([out, weekday_bus], ignore_index=True)
    by_feed_dups: dict[str, int] = {}
    weight = out["weight"].to_numpy()
    for day in days:
        col = f"dup_{day}"
        before = int(weight[out[day].to_numpy()].sum())
        removed = int(weight[out[col].to_numpy()].sum())
        report[day] = {
            "trips_before": before, "trips_after": before - removed,
            "duplicate_trips_removed": removed,
            "pct_removed": round(removed / before * 100, 2) if before else None,
        }
        for feed, n in out.loc[out[col], "feed"].value_counts().items():
            by_feed_dups[str(feed)] = by_feed_dups.get(str(feed), 0) + int(n)
    trips_by_feed = out.groupby("feed")["trip_id"]
    totals = trips_by_feed.nunique() if weekday_bus is not None else trips_by_feed.size()
    report["feeds_with_duplicates"] = len(by_feed_dups)
    report["top_duplicated_feeds"] = [
        {"feed": f, "duplicate_trip_days": n, "active_trips": int(totals.get(f, 0))}
        for f, n in sorted(by_feed_dups.items(), key=lambda kv: -kv[1])[:10]
    ]
    return out, report


def feed_duplicates(
    gtfs_dir: Path, *, cache_dir: Path | None = None, workers: int = 1, mode: str = "all",
    national: Mapping[str, str | None] | None = None,
    selection: FeedSelection | None = None,
) -> tuple[dict[str, dict[str, set[str]]], dict]:
    """Duplicate trip ids per feed and day type for the current catalog, plus the report.

    Trips are compared inside the ``mode`` set (bus trips against bus trips), on the
    same reference dates the counts use.
    """
    from aequitas.france import network

    cache_dir = cache_dir if cache_dir is not None else network.default_cache_dir(gtfs_dir)
    selection = selection if selection is not None else select_nap_feeds(gtfs_dir)
    if national is None:
        national = supply_reference_dates(
            selection, cache_dir=cache_dir, workers=workers, mode=mode,
        )
    else:
        national = {**national, "weekday": selection.weekday}
    weekday_bus = None
    if mode == "all":
        bus_scans, bus_dates = network.scan_bus_supply(selection, cache_dir, workers)
        flagged, _ = deduplicate_scans(bus_scans, bus_dates, days=("weekday",))
        weekday_bus = weekday_bus_rows(flagged)
        del bus_scans, flagged
    scans = network.scan_network(
        selection.paths, national, cache_dir,
        workers=workers, mode=mode, repaired_feeds=selection.repaired_feeds,
    )
    flagged, report = deduplicate_scans(scans, national, weekday_bus=weekday_bus)
    return _duplicate_trip_ids(flagged), report


def deduplicate_scans(
    scans: Mapping[str, dict], national: Mapping[str, str | None] | None,
    *, days: Sequence[str] = DAY_TYPES, weekday_bus: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, dict]:
    ok = [s for s in scans.values() if s.get("status") == "ok"]
    trip_frames = [s["trips"] for s in ok if len(s.get("trips", ()))]
    if not trip_frames:
        if weekday_bus is None or weekday_bus.empty:
            return pd.DataFrame(), {}
        trips = weekday_bus.iloc[:0]
    else:
        trips = pd.concat(trip_frames, ignore_index=True)
        keys = ["feed", "route_id", "route_type"]
        routes = pd.concat([s["routes"][keys] for s in ok if len(s.get("routes", ()))])
        trips = trips.merge(routes, on=["feed", "route_id"], how="left")
    ref_dates: dict[str, dict] = {}
    for s in ok:
        ref_dates.update((s.get("meta") or {}).get(REFERENCE_DATES, {}))
    return deduplicate_trips(
        trips, off_date=off_date_feeds(ref_dates, national), days=days, weekday_bus=weekday_bus,
    )


def weekday_bus_rows(flagged: pd.DataFrame) -> pd.DataFrame:
    """Use only weekday service from the deduplicated bus scan."""
    if flagged.empty:
        return flagged
    return flagged.loc[flagged["weekday"]].assign(
        saturday=False, sunday=False, dup_saturday=False, dup_sunday=False,
    )


def _duplicate_trip_ids(flagged: pd.DataFrame) -> dict[str, dict[str, set[str]]]:
    dups: dict[str, dict[str, set[str]]] = {}
    if flagged.empty:
        return dups
    for day in DAY_TYPES:
        hit = flagged.loc[flagged[f"dup_{day}"], ["feed", "trip_id"]]
        for feed, ids in hit.groupby("feed")["trip_id"]:
            dups.setdefault(str(feed), {})[day] = set(ids)
    return dups


def fallback_dates(
    feed_name: str, attrs: Mapping[str, object], national_dates: Mapping[str, str | None] | None,
) -> dict[str, dict[str, str | None]]:
    """Day types a feed is counted on its own date because the national date is inactive for it.

    Dropping such a feed would turn real service into false zeros, so it counts on its own
    date and is flagged: ``{day: {feed_date, national_date, reason}}``.
    """
    dates = (attrs.get(REFERENCE_DATES) or {}).get(feed_name, {})
    reasons = (attrs.get(REFERENCE_DATE_REASONS) or {}).get(feed_name, {})
    out: dict[str, dict[str, str | None]] = {}
    for day in DAY_TYPES:
        own, national = dates.get(day), (national_dates or {}).get(day)
        if own is not None and national is not None and own != national:
            out[day] = {"feed_date": own, "national_date": national, "reason": reasons.get(day)}
    return out


def _flex_boarding_stops(feed: ScheduleFeed, store: FeedTables, trip_ids: pd.Index) -> set[str]:
    """Resolve allowed pickup windows to fixed stops, without deriving departure times."""
    if "flex_windows" not in store.loaded or trip_ids.empty:
        return set()
    fixed_stops: set[str] = set()
    used_groups: set[str] = set()
    store.db.register("flex_active_trips", pd.DataFrame({"trip_id": trip_ids.astype(str)}))
    try:
        cursor = store.db.execute("""
            SELECT stop_id, location_group_id,
                   start_pickup_drop_off_window, end_pickup_drop_off_window
            FROM flex_windows SEMI JOIN flex_active_trips USING (trip_id)
            WHERE trim(pickup_type) <> '1' AND location_id = ''
        """)
        while not (visits := cursor.fetch_df_chunk(vectors_per_chunk=64)).empty:
            start = _gtfs_seconds(visits["start_pickup_drop_off_window"])
            end = _gtfs_seconds(visits["end_pickup_drop_off_window"])
            valid = visits.loc[end.gt(start)]
            fixed_stops.update(valid.loc[valid["location_group_id"].eq(""), "stop_id"])
            used_groups.update(valid.loc[valid["stop_id"].eq(""), "location_group_id"])
    finally:
        store.db.unregister("flex_active_trips")
    used_groups.discard("")
    if used_groups and {"location_groups.txt", "location_group_stops.txt"} <= feed.members.keys():
        try:
            groups = feed.table("location_groups.txt")["location_group_id"]
            members = feed.table("location_group_stops.txt")[["location_group_id", "stop_id"]]
            valid_groups = used_groups.intersection(groups)
            fixed_stops.update(
                members.loc[members["location_group_id"].isin(valid_groups), "stop_id"],
            )
        except (KeyError, pd.errors.EmptyDataError, pd.errors.ParserError) as exc:
            logger.warning("Invalid Flex location group tables in {}: {}", feed.filename, exc)
    return fixed_stops - {""}


def count_stop_service(
    zf: ZipFile, stop_times_name: str, flags: pd.DataFrame, served_only: pd.Index | None = None,
) -> pd.DataFrame:
    """Per-stop weekday, weekday evening, Saturday and Sunday departures plus the weekday span.

    One pass over stop_times. Weekday, evening and Sunday follow the shared
    ``core.gtfs_calendar.count_stop_service`` rule exactly. A day type with no reference
    date in this feed is NULL, as there with ``unavailable_as_null``; the span follows weekday.
    ``served_only`` trips (active before cross-feed trip de-dup) count toward nothing but
    ``attrs[SERVED_STOPS]``, the stops served before de-dup (FR-2 §2 stop-owner rank).
    """
    frequencies = read_frequencies(zf)
    dated = flags[list(DAY_TYPES)].assign(_counted=True)
    if served_only is not None and len(served_only):
        extra = served_only.difference(dated.index)
        dated = pd.concat([dated, pd.DataFrame(
            {**{d: False for d in DAY_TYPES}, "_counted": False}, index=extra,
        )])
    active = dated[list(DAY_TYPES)].any(axis=1) | ~dated["_counted"]
    templates = dated.index[active].intersection(pd.Index(list(frequencies)))
    with stop_visit_store(
        zf, stop_times_name, dated.index, frequencies, templates, chunk_size=400_000, max_rows=None,
    ) as con:
        con.register("day_flags", dated.rename_axis("trip_id").reset_index())
        try:
            result = con.execute("""
                SELECT stop_id, count(*) FILTER (WHERE weekday) AS weekday,
                       count(*) FILTER (WHERE weekday AND dep_min >= ?) AS evening,
                       count(*) FILTER (WHERE sunday) AS sunday,
                       count(*) FILTER (WHERE saturday) AS saturday,
                       min(dep_min) FILTER (WHERE weekday) AS first_dep_min,
                       max(dep_min) FILTER (WHERE weekday) AS last_dep_min,
                       count(*) FILTER (WHERE _counted) AS _counted_visits,
                       count(*) FILTER (WHERE weekday OR saturday OR sunday OR NOT _counted)
                           AS _served_visits
                FROM stop_visits JOIN day_flags USING (trip_id)
                GROUP BY stop_id
            """, [EVENING_START_MIN]).fetchdf()
        finally:
            con.unregister("day_flags")
    served = set(result.loc[result["_served_visits"].gt(0), "stop_id"].astype(str))
    served.discard("")
    result = result.loc[result["_counted_visits"].gt(0)].drop(
        columns=["_counted_visits", "_served_visits"],
    ).reset_index(drop=True)
    for col in TIME_COLUMNS:
        result[col] = result[col].astype("Int64")
    result.attrs.update(flags.attrs)
    result.attrs[SERVED_STOPS] = len(served)
    missing = unavailable_day_types(result)
    follows = {"evening": "weekday", "first_dep_min": "weekday", "last_dep_min": "weekday"}
    for col in ("weekday", "evening", "saturday", "sunday", *TIME_COLUMNS):
        if follows.get(col, col) in missing:
            result[col] = pd.array([pd.NA] * len(result), dtype="Int64")
    return result


def per_stop_service(svc: pd.DataFrame) -> pd.DataFrame:
    """One row per stop: counts summed, the weekday span as earliest / latest departure.

    ``min_count=1``: a stop with no known value for a day type stays NULL rather than becoming 0.
    """
    grouped = svc.groupby("stop_id")
    out = grouped[[c for c in SERVICE_COLUMNS if c in svc]].sum(min_count=1)
    if "first_dep_min" in svc:
        out["first_dep_min"] = grouped["first_dep_min"].min()
    if "last_dep_min" in svc:
        out["last_dep_min"] = grouped["last_dep_min"].max()
    return out.reset_index()


def harvest_one_gtfs(
    zip_path: Path, prefix: str, *, mode: str,
    national_dates: Mapping[str, str | None] | None = None,
    duplicates: Mapping[str, set[str]] | None = None,
    repair: bool = False,
    weekday_bus_ids: set[str] | None = None,
    weekday_bus_served_ids: set[str] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Stops + per-stop service for one NAP zip. Calendar may be dates-only.

    ``duplicates`` maps day type -> trip ids another feed already publishes
    (``deduplicate_trips``); they are not counted again.
    In all-mode, ``weekday_bus_ids`` supplies the kept bus trips for weekday stop visits.
    """
    allowed = BUS_ROUTE_TYPES if mode == "bus" else ALL_PT_ROUTE_TYPES
    empty_stops = pd.DataFrame(columns=["stop_id", "stop_lat", "stop_lon"])
    empty_svc = pd.DataFrame(columns=["stop_id", *SERVICE_COLUMNS, *TIME_COLUMNS])
    meta = {"agencies": [], "n_routes": 0, "prefix": prefix}
    overrides = reference_date_overrides(zip_path.name)
    try:
        with ScheduleFeed(zip_path) as zf:
            if repair:
                zf.repair()
            names = {Path(n).name.lower(): n for n in zf.namelist()}
            if "stops.txt" not in names or "routes.txt" not in names:
                return empty_stops, empty_svc, meta
            stops = zf.table("stops.txt")
            routes = zf.table("routes.txt")
            if "stop_lat" not in stops.columns or "stop_id" not in stops.columns:
                return empty_stops, empty_svc, meta
            routes["route_type"] = pd.to_numeric(routes.get("route_type"), errors="coerce")
            keep_routes = set(routes.loc[
                routes["route_type"].isin(allowed) & routes["route_id"].ne(""), "route_id",
            ])
            if not keep_routes:
                return empty_stops, empty_svc, meta
            svc = empty_svc
            eligible_stops: set[str] = set()
            weekday_stops: set[str] = set()
            if {"trips.txt", "stop_times.txt"}.issubset(names):
                trips = _nap_trips(zf, names["trips.txt"])
                # Reference dates follow this mode's own trips (bus date from bus trips, not from rail).
                mode_trips = trips.loc[trips["route_id"].isin(keep_routes)]
                with calendar_view(zf) as (cal, ignored):
                    usable = {Path(n).name.lower() for n in cal.namelist()} & set(_CALENDAR_COLUMNS)
                    # No calendar table at all: stops exist but no day can be chosen (same rule as network.py).
                    undated = not usable
                    if undated:
                        flags = pd.DataFrame(
                            False, index=pd.Index(mode_trips["trip_id"]), columns=list(DAY_TYPES),
                        )
                        flags.attrs[REFERENCE_DATES] = {zip_path.name: dict.fromkeys(DAY_TYPES)}
                        flags.attrs[REFERENCE_DATE_REASONS] = {zip_path.name: dict.fromkeys(DAY_TYPES, "no_calendar")}
                    else:
                        flags = supply_trip_flags(
                            cal, mode_trips, overrides, national_dates,
                        )
                if ignored:
                    meta["calendar_tables_ignored"] = ignored
                pre_dedup = flags.copy()
                for day, trip_ids in (duplicates or {}).items():
                    hit = flags.index.isin(trip_ids)
                    meta[f"duplicate_{day}_trips"] = int((hit & flags[day].to_numpy()).sum())
                    flags.loc[hit, day] = False
                if weekday_bus_ids is not None:
                    bus_routes = routes.loc[routes["route_type"].isin(BUS_ROUTE_TYPES), "route_id"]
                    bus_trips = mode_trips.loc[mode_trips["route_id"].isin(bus_routes), "trip_id"]
                    flags.loc[flags.index.isin(bus_trips), "weekday"] = False
                    flags.loc[flags.index.isin(weekday_bus_ids), "weekday"] = True
                    # The stop-owner rank counts bus trips before de-dup (FR-2 §2): every bus
                    # trip running on the bus weekday, duplicates included.
                    pre_dedup.loc[pre_dedup.index.isin(bus_trips), "weekday"] = False
                    pre_dedup.loc[
                        pre_dedup.index.isin(weekday_bus_served_ids or weekday_bus_ids), "weekday"
                    ] = True
                pre_active = pre_dedup.index[pre_dedup[list(DAY_TYPES)].any(axis=1)]
                flex_trip_ids = flags.index[flags["weekday"]]
                # A day type with no reference date is NULL, not 0 (callers decide per day type).
                active_flags = flags.loc[flags["weekday"] | flags["saturday"] | flags["sunday"]]
                with scheduled_stop_times(zf) as store:
                    svc = count_stop_service(
                        zf, names["stop_times.txt"], flags if undated else active_flags,
                        served_only=None if undated else pre_active,
                    )
                    weekday_stops = _flex_boarding_stops(zf, store, flex_trip_ids)
                svc = svc.loc[svc["stop_id"].ne("")].copy()
                weekday_stops.update(svc.loc[svc["weekday"].gt(0), "stop_id"])
                eligible_stops = weekday_stops | set(
                    svc.loc[svc["saturday"].gt(0) | svc["sunday"].gt(0), "stop_id"]
                )
                fallback = fallback_dates(zip_path.name, svc.attrs, national_dates)
                svc["weekday_fallback"] = (
                    svc["weekday"] if "weekday" in fallback else pd.Series(0, index=svc.index, dtype="Int64")
                )
                if not undated:
                    # A dated feed with no date for a day type runs nothing that day: a real 0.
                    # An undated feed (no calendar) stays NULL and is not summed into 0 downstream.
                    for col in ("weekday", "evening", "saturday", "sunday"):
                        svc[col] = svc[col].fillna(0).astype("Int64")
                else:
                    meta["undated"] = True
                meta.update(svc.attrs)
                if undated:
                    meta.pop(SERVED_STOPS, None)
                meta[FALLBACK_FEEDS] = {zip_path.name: fallback} if fallback else {}
            stops = stops[stops["stop_id"].isin(eligible_stops)].copy()
            stops["weekday_covered"] = stops["stop_id"].isin(weekday_stops)
            stops["stop_id"] = prefix + ":" + stops["stop_id"]
            stops = clip_fr_stops(stops)
            svc["stop_id"] = prefix + ":" + svc["stop_id"]
            if "agency.txt" in names:
                ag = zf.table("agency.txt")
                name_col = "agency_name" if "agency_name" in ag.columns else "agency_id"
                meta["agencies"] = [
                    {"name": str(n), "agency_id": prefix + ":" + str(i), "n_routes": 1}
                    for i, n in zip(ag.get("agency_id", ag.index).astype(str), ag[name_col].astype(str), strict=True)
                ]
            meta["n_routes"] = int(len(keep_routes))
            return stops, svc, meta
    except Exception as exc:  # noqa: BLE001
        logger.warning("GTFS unreadable {}: {}", zip_path.name, exc)
        return empty_stops, empty_svc, meta


def _harvest_job(args: tuple) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    zp, prefix, mode, national_dates, duplicates, repair, weekday_bus_ids, served_ids = args
    return harvest_one_gtfs(
        zp, prefix, mode=mode, national_dates=national_dates, duplicates=duplicates, repair=repair,
        weekday_bus_ids=weekday_bus_ids, weekday_bus_served_ids=served_ids,
    )


def _feed_rank(feeds: pd.Series, feed_sizes: Mapping[str, int] | None) -> pd.Series:
    counts = feeds.map(feeds.value_counts())
    if not feed_sizes:
        return counts
    return feeds.map(feed_sizes).fillna(counts).astype(int)


def collapse_cross_feed_stops(
    stops: pd.DataFrame, svc: pd.DataFrame, *, bus_stop_ids: Collection[str] = (),
    feed_sizes: Mapping[str, int] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """One stop where several feeds publish the same point (identical to 1 m), as England dedups by id.

    The narrower feed owns a coordinate, the same priority as ``deduplicate_trips``: the feed
    serving the fewest stops before trip de-dup (``feed_sizes``, FR-2 §2; else its stop count
    in ``stops``), then the sorted-first prefix. The key is the point rounded to 6 then 5
    decimals and the trimmed name, case and accents kept (FR-2 §2). A local AOM feed thus
    keeps its ids against a regional aggregate. Copies from other feeds are folded into the
    owner's id and their service counts summed. Same-feed stops are never merged.
    Only stops that also carry the same non-empty ``stop_name`` fold: two publishers
    naming the same point alike are one stop; unnamed or differently named stops stay apart.
    In all-mode, an existing bus owner keeps the point so the bus catchment is preserved.
    """
    report = {"stops_before": int(len(stops)), "stops_after": int(len(stops))}
    if stops.empty or "stop_name" not in stops:
        return stops, svc, report
    name = stops["stop_name"].fillna("").astype(str).str.strip()
    named = name.ne("")
    feeds = stops["stop_id"].str.split(":", n=1).str[0]
    work = stops.loc[named].assign(
        _feed=feeds[named],
        _size=_feed_rank(feeds, feed_sizes)[named],
        _lat=stops.loc[named, "stop_lat"].round(6).round(5),
        _lon=stops.loc[named, "stop_lon"].round(6).round(5),
        _name=name[named],
    )
    order = ["_lat", "_lon", "_name", "_size", "_feed", "stop_id"]
    if len(bus_stop_ids):
        work["_other"] = ~work["stop_id"].isin(bus_stop_ids)
        order.insert(3, "_other")
    work = work.sort_values(order, kind="stable")
    grp = work.groupby(["_lat", "_lon", "_name"], sort=False)
    owner_feed = grp["_feed"].transform("first")
    owner_id = grp["stop_id"].transform("first")
    fold = work["_feed"].ne(owner_feed)
    if not fold.any():
        return stops, svc, report
    remap = dict(zip(work.loc[fold, "stop_id"], owner_id[fold], strict=True))
    attrs = dict(svc.attrs)
    # .map, not .replace: replace with a six-figure dict is quadratic and never finished on the full set.
    svc = svc.assign(stop_id=svc["stop_id"].map(remap).fillna(svc["stop_id"]))
    svc = per_stop_service(svc)
    svc.attrs.update(attrs)
    kept = stops[~stops["stop_id"].isin(remap)].reset_index(drop=True)
    if "weekday_covered" in stops:
        covered_owners = stops.loc[stops["weekday_covered"], "stop_id"].map(remap).dropna()
        kept["weekday_covered"] |= kept["stop_id"].isin(covered_owners)
    report["stops_after"] = int(len(kept))
    return kept, svc, report


def merge_nap_feeds(
    gtfs_dir: Path, *, mode: str, dedup: bool = True, workers: int = 1,
    cache_dir: Path | None = None, selection: FeedSelection | None = None,
    bus_stops: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Stops and per-stop service from the dated local NAP inputs.

    ``dedup`` removes trips (and cross-feed stop copies) that a narrower feed already
    publishes, so overlapping AOM/regional feeds do not double count departures.
    All-mode can reuse the folded bus stops from the same selection to keep their locations.
    """
    from aequitas.france import network

    selection = selection if selection is not None else select_nap_feeds(gtfs_dir)
    zips = selection.paths
    cache_dir = cache_dir if cache_dir is not None else network.default_cache_dir(gtfs_dir)
    national_dates = supply_reference_dates(
        selection, cache_dir=cache_dir, workers=workers, mode=mode,
    )
    if mode != "all":
        bus_stops = None
    bus_ids = None
    bus_served_ids = None
    weekday_bus = None
    flagged, dedup_report = pd.DataFrame(), {}
    if dedup:
        if mode == "all":
            bus_scans, bus_dates = network.scan_bus_supply(selection, cache_dir, workers)
            bus_flagged, _ = deduplicate_scans(
                bus_scans, bus_dates, days=DAY_TYPES if bus_stops is None else ("weekday",),
            )
            del bus_scans
            weekday_bus = weekday_bus_rows(bus_flagged)
            if bus_stops is None:
                bus_stops, _, _ = _harvest_nap_feeds(
                    selection, "bus", workers, bus_dates, _duplicate_trip_ids(bus_flagged), {},
                    dedup=True,
                )
            bus_ids, bus_served_ids = {}, {}
            if not weekday_bus.empty:
                kept = weekday_bus.loc[~weekday_bus["dup_weekday"]]
                bus_ids = {str(feed): set(ids) for feed, ids in kept.groupby("feed")["trip_id"]}
                bus_served_ids = {
                    str(feed): set(ids) for feed, ids in weekday_bus.groupby("feed")["trip_id"]
                }
            del bus_flagged
        scans = network.scan_network(
            zips, national_dates, cache_dir,
            workers=workers, mode=mode, repaired_feeds=selection.repaired_feeds,
        )
        flagged, dedup_report = deduplicate_scans(scans, national_dates, weekday_bus=weekday_bus)
        del scans, weekday_bus
    dups = _duplicate_trip_ids(flagged)
    del flagged
    return _harvest_nap_feeds(
        selection, mode, workers, national_dates, dups, dedup_report,
        dedup=dedup, bus_stops=bus_stops, bus_ids=bus_ids, bus_served_ids=bus_served_ids,
    )


def _harvest_nap_feeds(
    selection: FeedSelection, mode: str, workers: int, national_dates: dict[str, str | None],
    dups: dict[str, dict[str, set[str]]], dedup_report: dict,
    *, dedup: bool, bus_stops: pd.DataFrame | None = None,
    bus_ids: dict[str, set[str]] | None = None,
    bus_served_ids: dict[str, set[str]] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    zips = selection.paths
    stop_frames: list[pd.DataFrame] = []
    svc_frames: list[pd.DataFrame] = []
    agencies: list[dict] = []
    reference_dates: dict[str, dict[str, str | None]] = {}
    reasons: dict[str, dict[str, str]] = {}
    fallbacks: dict[str, dict[str, dict[str, str | None]]] = {}
    n_routes = 0
    repaired_feeds = selection.repaired_feeds
    jobs = [
        (zp, zp.stem, mode, national_dates, dups.get(zp.stem), zp.name in repaired_feeds,
         bus_ids.get(zp.stem, set()) if bus_ids is not None else None,
         bus_served_ids.get(zp.stem, set()) if bus_served_ids is not None else None)
        for zp in zips
    ]
    if workers > 1 and len(jobs) > 1:  # feeds are independent: count them in parallel
        with ProcessPoolExecutor(max_workers=workers) as pool:
            harvested = list(pool.map(_harvest_job, jobs, chunksize=2))
    else:
        harvested = [_harvest_job(j) for j in jobs]
    served_sizes: dict[str, int] = {}
    for job, (stops, svc, meta) in zip(jobs, harvested, strict=True):
        if SERVED_STOPS in meta:
            served_sizes[job[1]] = int(meta.pop(SERVED_STOPS))
        if not stops.empty:
            keep = [
                c for c in ("stop_id", "stop_lat", "stop_lon", "stop_name", "weekday_covered")
                if c in stops
            ]
            stop_frames.append(stops[keep])
        if not svc.empty:
            svc_frames.append(svc)
        agencies.extend(meta.get("agencies") or [])
        reference_dates.update(svc.attrs.get(REFERENCE_DATES, {}))
        reasons.update(svc.attrs.get(REFERENCE_DATE_REASONS, {}))
        fallbacks.update(meta.get(FALLBACK_FEEDS) or {})
        n_routes += int(meta.get("n_routes") or 0)
    if len(zips) == 1:
        national_dates.update(reference_dates.get(zips[0].name, {}))
        national_dates["weekday"] = selection.weekday
    stops = pd.concat(stop_frames, ignore_index=True) if stop_frames else pd.DataFrame(
        columns=["stop_id", "stop_lat", "stop_lon"]
    )
    svc = pd.concat(svc_frames, ignore_index=True) if svc_frames else pd.DataFrame(
        columns=["stop_id", *SERVICE_COLUMNS, *TIME_COLUMNS]
    )
    # Stop-level counts: a dated feed with no date for a day type runs nothing that day (real 0);
    # an undated feed (no calendar) is NULL, never 0. A day type NO feed has a date for is unknown, not 0:
    # ``svc.attrs`` carries the reference dates and ``attach_service_flags`` NULLs those columns
    # per IRIS (``mask_unavailable_service``), so the stop table never claims a zero there.
    probe = pd.DataFrame()
    probe.attrs[REFERENCE_DATES] = reference_dates
    unavailable = unavailable_day_types(probe)
    # Counts stay nullable: a NULL is an undated feed (no calendar) or a day type no feed dates, and
    # it is never summed into 0 here. Dated feeds already hold a real 0 for a day they do not run.
    for col in (*SERVICE_COLUMNS, *TIME_COLUMNS):
        if col in svc:
            svc[col] = svc[col].astype("Int64")
    stop_report: dict = {}
    if dedup:
        if bus_stops is not None:
            missing = bus_stops.loc[~bus_stops["stop_id"].isin(stops["stop_id"])]
            if not missing.empty:
                if "weekday_covered" not in missing:
                    missing = missing.assign(weekday_covered=True)
                stops = pd.concat([stops, missing], ignore_index=True)
        stops, svc, stop_report = collapse_cross_feed_stops(
            stops, svc, bus_stop_ids=bus_stops["stop_id"] if bus_stops is not None else (),
            feed_sizes=served_sizes,
        )
    svc.attrs.update({
        REFERENCE_DATES: reference_dates,
        REFERENCE_DATE_REASONS: reasons,
        NATIONAL_REFERENCE_DATES: national_dates,
        FALLBACK_FEEDS: fallbacks,
    })
    extras = {
        "agencies": agencies, "n_routes": n_routes, "n_feeds": len(zips),
        "mode": mode, "dedup": dedup_report, "stop_dedup": stop_report, **svc.attrs,
        "unavailable_day_types": sorted(unavailable),
        "n_fallback_feeds": len(fallbacks),
        "n_undated_feeds": sum(1 for _s, _v, m in harvested if m.get("undated")),
        "feed_selection": selection.catalogue_provenance,
        "carpool_routes": carpool_route_table(selection.records).astype(object)
        .where(lambda f: f.notna(), None).to_dict("records"),
    }
    logger.info("NAP merge {}: {} stops, {} service rows, {} feeds", mode, len(stops), len(svc), len(zips))
    return stops, svc, extras


def join_iris_stops(areas: pd.DataFrame, stops: pd.DataFrame, *, walk_m: float = WALK_M) -> pd.DataFrame:
    out = areas.copy()
    if "weekday_covered" in stops:
        stops = stops.loc[stops["weekday_covered"]]
    if stops.empty:
        out["stop_count"] = 0
        out["nearest_stop_m"] = np.nan
        out["within_400m"] = False
        return out
    sa_xy = _l93_xy(out["lat"].astype(float).to_numpy(), out["lon"].astype(float).to_numpy())
    st_xy = _l93_xy(stops["stop_lat"].astype(float).to_numpy(), stops["stop_lon"].astype(float).to_numpy())
    valid = np.isfinite(st_xy).all(axis=1)
    st_xy = st_xy[valid]
    from scipy.spatial import cKDTree

    tree = cKDTree(st_xy)
    counts = tree.query_ball_point(sa_xy, r=walk_m, return_length=True)
    dist, _ = tree.query(sa_xy, k=1)
    out["stop_count"] = np.asarray(counts, dtype=int)
    out["nearest_stop_m"] = np.asarray(dist, dtype=float)
    out["within_400m"] = out["stop_count"] > 0
    return out


def attach_service_flags(
    areas: pd.DataFrame,
    stop_times: pd.DataFrame | None,
    stops: pd.DataFrame,
) -> pd.DataFrame:
    """Per-IRIS departures within 400 m on the reference dates.

    ``fallback_feed_share`` = share of an IRIS's weekday departures that come from feeds counted
    on their own date (their national date was inactive). A day type no feed has a date for is
    NULL (``mask_unavailable_service``), never 0.
    """
    out = areas.copy()
    if stop_times is None or stop_times.empty or stops.empty:
        out["weekday_trips"] = 0
        out["evening_trips"] = 0
        out["saturday_trips"] = 0
        out["sunday_trips"] = 0
        _null_departure_span(out)
        out["evening_isolated"] = True
        out["sunday_desert"] = True
        out["no_service"] = True
        out["sqi"] = 0.0
        out["fallback_feed_share"] = np.nan
        if stop_times is None:
            return out
        return _mask_unavailable(out, unavailable_day_types(stop_times))
    st = stop_times.copy()
    st["stop_id"] = st["stop_id"].astype(str)
    # NULL = unknown for that stop's feed: kept, never turned into 0.
    for c in (*SERVICE_COLUMNS, *TIME_COLUMNS):
        if c in st:
            st[c] = st[c].astype("Int64")
    per_stop = per_stop_service(st)
    if "weekday_fallback" not in per_stop:
        per_stop["weekday_fallback"] = 0
    stop_xy = stops[["stop_id", "stop_lat", "stop_lon"]].copy()
    stop_xy["stop_id"] = stop_xy["stop_id"].astype(str)
    per_stop = per_stop.merge(stop_xy, on="stop_id", how="left").dropna(subset=["stop_lat", "stop_lon"])
    fallback_trips = np.zeros(len(out))
    if per_stop.empty:
        out["weekday_trips"] = 0
        out["evening_trips"] = 0
        out["saturday_trips"] = 0
        out["sunday_trips"] = 0
        _null_departure_span(out)
    else:
        sa_xy = _l93_xy(out["lat"].astype(float).to_numpy(), out["lon"].astype(float).to_numpy())
        st_xy = _l93_xy(per_stop["stop_lat"].astype(float).to_numpy(), per_stop["stop_lon"].astype(float).to_numpy())
        from scipy.spatial import cKDTree

        tree = cKDTree(st_xy)
        neigh = tree.query_ball_point(sa_xy, r=WALK_M)
        def _col(name: str) -> np.ndarray:
            if name not in per_stop:  # input harvested before the column existed: unknown, not 0
                return np.full(len(per_stop), np.nan)
            return per_stop[name].astype("Float64").to_numpy(dtype=float, na_value=np.nan)

        def _area_counts(values: np.ndarray) -> pd.Series:
            """Sum of observed stops; NULL when stops are near but none was observed; 0 with no stop near."""
            res = np.zeros(len(neigh))
            for i, ix in enumerate(neigh):
                if ix:
                    v = values[ix]
                    res[i] = np.nan if np.isnan(v).all() else float(np.nansum(v))
            return pd.Series(res, index=out.index).astype("Int64")

        def _area_extreme(values: np.ndarray, pick: Callable[[np.ndarray], float]) -> pd.Series:
            """Earliest / latest departure over stops within 400 m; NULL if none near has one."""
            res = np.full(len(neigh), np.nan)
            for i, ix in enumerate(neigh):
                if ix:
                    v = values[ix]
                    v = v[~np.isnan(v)]
                    if v.size:
                        res[i] = pick(v)
            return pd.Series(res, index=out.index).astype("Int64")

        out["weekday_trips"] = _area_counts(_col("weekday"))
        out["evening_trips"] = _area_counts(_col("evening"))
        out["saturday_trips"] = _area_counts(_col("saturday"))
        out["sunday_trips"] = _area_counts(_col("sunday"))
        # England b2 (processing/service_quality.py): min of stop firsts, max of stop lasts.
        out["first_departure_min"] = _area_extreme(_col("first_dep_min"), np.min)
        out["last_departure_min"] = _area_extreme(_col("last_dep_min"), np.max)
        fb = _col("weekday_fallback")
        fallback_trips = np.array([float(np.nansum(fb[ix])) if ix else 0.0 for ix in neigh])
    # Int64 comparisons keep NULL: an unknown day is never "no service" / isolated / a desert.
    out["no_service"] = out["weekday_trips"].eq(0)
    out["evening_isolated"] = out["evening_trips"].eq(0)
    out["sunday_desert"] = out["sunday_trips"].eq(0)
    wk = out["weekday_trips"].astype("Float64").to_numpy(dtype=float, na_value=np.nan)
    mx = max(float(np.nanmax(wk)) if np.isfinite(wk).any() else 1.0, 1.0)
    out["sqi"] = (np.log1p(wk) / math.log1p(mx) * 100.0).clip(0, 100)
    weekday = wk
    with np.errstate(invalid="ignore", divide="ignore"):
        out["fallback_feed_share"] = np.where(weekday > 0, fallback_trips / weekday, np.nan)
    return _mask_unavailable(out, unavailable_day_types(stop_times))


def _null_departure_span(out: pd.DataFrame) -> None:
    """No stop with a departure: the span does not exist, so NULL, never 0."""
    for col in ("first_departure_min", "last_departure_min"):
        out[col] = pd.array([pd.NA] * len(out), dtype="Int64")


def _mask_unavailable(out: pd.DataFrame, unavailable: set[str]) -> pd.DataFrame:
    """Shared weekday / Sunday masking plus France's Saturday count and weekday span."""
    out = mask_unavailable_service(out, unavailable)
    if "weekday" in unavailable:
        _null_departure_span(out)
    if "saturday" in unavailable:
        out["saturday_trips"] = pd.array([pd.NA] * len(out), dtype="Int64")
    return out


def verify_weekday_bus_subset(areas_by_mode: Mapping[str, pd.DataFrame]) -> None:
    """Reject service snapshots that lose observed bus departures in all-mode."""
    if not {"all", "bus"} <= areas_by_mode.keys():
        return
    bus, all_modes = areas_by_mode["bus"], areas_by_mode["all"]
    if "weekday_trips" not in bus or "weekday_trips" not in all_modes:
        return
    bus_counts = bus.set_index("iris_code")["weekday_trips"].dropna()
    all_counts = all_modes.set_index("iris_code")["weekday_trips"].reindex(bus_counts.index)
    lost = bus_counts[bus_counts.gt(all_counts) | (bus_counts.gt(0) & all_counts.isna())]
    if not lost.empty:
        examples = ", ".join(map(str, lost.index[:5]))
        raise ValueError(
            f"All-mode weekday service omits bus departures in {len(lost)} IRIS: {examples}"
        )


def fill_arrondissement_density(areas: pd.DataFrame, density: pd.DataFrame | None) -> pd.DataFrame:
    """IRIS of Paris, Lyon and Marseille arrondissements take their parent commune's density level.

    The INSEE grid has no arrondissement rows; without this they were silently called rural.
    ``density``: columns ``com`` and ``density_level`` (``demographics.read_density``).
    """
    out = areas.copy()
    if density is None or density.empty or "density_level" not in out or "com" not in out:
        return out
    level = density.drop_duplicates("com").set_index("com")["density_level"]
    missing = pd.to_numeric(out["density_level"], errors="coerce").isna()
    parent = out["com"].astype(str).map(ARRONDISSEMENT_PARENT)
    out.loc[missing & parent.notna(), "density_level"] = parent[missing & parent.notna()].map(level)
    return out


def assign_urban_rural(areas: pd.DataFrame) -> pd.DataFrame:
    """Urban = INSEE density levels 1–4, rural = 5–7. No level -> null, never rural."""
    out = areas.copy()
    dens = pd.to_numeric(out.get("density_level"), errors="coerce")
    out["urban_rural"] = pd.Series(np.where(dens.le(URBAN_DENSITY_MAX), "urban", "rural"), index=out.index, dtype="object")
    out.loc[dens.isna(), "urban_rural"] = None
    return out


def fedi_decile_from_score(series: pd.Series) -> pd.Series:
    """Higher EDI = more deprived. Decile 1 = most deprived. Null stays null."""
    out = pd.Series(np.nan, index=series.index, dtype="float")
    valid = pd.to_numeric(series, errors="coerce").notna()
    if int(valid.sum()) < 10:
        return out
    ranks = series.loc[valid].rank(method="average", ascending=False)
    out.loc[valid] = pd.qcut(ranks, 10, labels=False, duplicates="drop") + 1
    return out


# England/Ireland/Netherlands column names the shared warehouse writer expects. They are
# NOT stored on the France tables: F-EDI is a French index, and a column called
# ``imd_decile`` that holds F-EDI invites a cross-country axis (domain rule: in-country only).
WAREHOUSE_ALIASES = {
    "imd_decile": "fedi_decile", "imd_score": "fedi_score",
    "hp_decile": "fedi_decile", "hp_relative": "fedi_score",
    "ses_decile": "fedi_decile", "ses_score": "fedi_score",
    "lsoa_code": "iris_code", "sa_code": "iris_code",
}


def apply_warehouse_aliases(areas: pd.DataFrame) -> pd.DataFrame:
    """Copy of ``areas`` with the shared-warehouse column names, applied at the write boundary only.

    The copy is marked ``attrs["fedi_aliases"]`` so a reader can tell the score is F-EDI.
    """
    out = areas.copy()
    for alias, source in WAREHOUSE_ALIASES.items():
        if source in out.columns:
            out[alias] = out[source]
    out.attrs["fedi_aliases"] = dict(WAREHOUSE_ALIASES)
    return out


def build_fr_areas(
    *,
    areas: pd.DataFrame,
    stops: pd.DataFrame,
    stop_times: pd.DataFrame | None = None,
    density: pd.DataFrame | None = None,
    sfca: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """IRIS table: NAP stops/service joined to F-EDI, density, population.

    ``density`` fills arrondissement IRIS from their parent commune. ``sfca`` is the
    FR-3 2SFCA output (``iris_code``, ``sfca_score_norm``); without it the column is
    null: ``within_400m`` is a yes/no, not an accessibility score.
    """
    need = {"iris_code", "lat", "lon", "population"}
    missing = need - set(areas.columns)
    if missing:
        raise ValueError(f"areas missing {missing}")
    joined = join_iris_stops(areas, stops)
    joined = attach_service_flags(joined, stop_times, stops)
    if stop_times is not None:
        joined.attrs.update(reference_provenance(stop_times))
        if FALLBACK_FEEDS in stop_times.attrs:
            joined.attrs[FALLBACK_FEEDS] = stop_times.attrs[FALLBACK_FEEDS]
    if "fedi_score" in joined.columns:
        joined["fedi_decile"] = fedi_decile_from_score(joined["fedi_score"])
    else:
        joined["fedi_decile"] = np.nan
        joined["fedi_score"] = np.nan
    if "region" not in joined.columns:
        joined["region"] = "unknown"
    if "name" not in joined.columns:
        joined["name"] = joined["iris_code"].astype(str)
    joined = assign_urban_rural(fill_arrondissement_density(joined, density))
    # Per-capita rates require a finite, positive census population.
    pop = pd.to_numeric(joined["population"], errors="coerce")
    pop = pop.where(np.isfinite(pop) & pop.gt(0))
    joined["trips_per_capita"] = joined["weekday_trips"].astype(float) / pop
    joined["stops_per_1k"] = joined["stop_count"].astype(float) / pop * 1000.0
    joined["sfca_score_norm"] = np.nan
    if sfca is not None and {"iris_code", "sfca_score_norm"}.issubset(sfca.columns):
        by_iris = sfca.drop_duplicates("iris_code").set_index("iris_code")["sfca_score_norm"]
        joined["sfca_score_norm"] = joined["iris_code"].map(by_iris).astype(float)
    return joined


def write_processed(areas: pd.DataFrame, processed_dir: Path, *, mode: str) -> dict[str, Path]:
    fr = processed_dir / "france"
    fr.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    demo = fr / f"iris_table_{mode}.parquet"
    areas.to_parquet(demo, index=False)
    paths["iris_table"] = demo
    if REFERENCE_DATES in areas.attrs:
        provenance = fr / f"gtfs_reference_dates_{mode}.json"
        records = reference_provenance(areas)
        if FALLBACK_FEEDS in areas.attrs:  # feeds counted on their own date (per-feed date map for reach.py)
            records[FALLBACK_FEEDS] = areas.attrs[FALLBACK_FEEDS]
        provenance.write_text(dumps(records, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        paths["gtfs_provenance"] = provenance
    if mode == "bus":
        atomic_parquet(areas, fr / IRIS_TABLE_FILE)
        cents = fr / "iris_centroids.parquet"
        areas[["iris_code", "lat", "lon", "population", "fedi_decile", "region", "name"]].rename(
            columns={"iris_code": "area", "population": "pop", "fedi_decile": "imd_decile"}
        ).to_parquet(cents, index=False)
        paths["centroids"] = cents
    return paths


def main() -> None:
    """Merge the current NAP catalog into stops + per-stop service and print totals (writes nothing)."""
    import argparse
    from time import perf_counter

    ap = argparse.ArgumentParser(description=main.__doc__)
    ap.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    ap.add_argument("--mode", choices=("bus", "all"), default="bus")
    ap.add_argument("--no-dedup", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()
    t0 = perf_counter()
    stops, svc, extras = merge_nap_feeds(
        args.raw_dir / "france" / "nap_gtfs", mode=args.mode, dedup=not args.no_dedup, workers=args.workers,
    )
    summary = {
        "mode": args.mode, "dedup": not args.no_dedup, "feeds": extras["n_feeds"],
        "stops": int(len(stops)), "stop_service_rows": int(len(svc)),
        "weekday_departures": int(svc["weekday"].sum()), "evening_departures": int(svc["evening"].sum()),
        "sunday_departures": int(svc["sunday"].sum()),
        "trip_dedup": {k: v for k, v in extras.get("dedup", {}).items() if k in DAY_TYPES},
        "stop_dedup": extras.get("stop_dedup"), "seconds": round(perf_counter() - t0, 1),
        "national_reference_dates": extras.get(NATIONAL_REFERENCE_DATES),
    }
    print(dumps(summary, indent=1))


if __name__ == "__main__":
    main()
