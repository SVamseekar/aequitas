"""Build France scheme screens from the pinned NAP snapshot and reviewed outturn."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import shutil
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

import duckdb
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import shapely
from loguru import logger
from scipy.spatial import cKDTree

from aequitas.analytics import appraisal, france_externalities, france_prices
from aequitas.analytics.appraisal import (
    REASONS,
    AnnualInputs,
    Evidence,
    FranceBusEmissionFactor,
    Scheme,
    SchemeKey,
    appraise,
    france_added_bus_vehicle_km,
    france_bus_emissions_tonnes,
    load_schemes,
    parameters,
)
from aequitas.analytics.france_prices import (
    carbon_unit_price,
    common_price_scheme,
)
from aequitas.analytics.france_prices import (
    rebase_euros as rebase_france_euros,
)
from aequitas.core.gtfs_calendar import (
    _active_service_ids,
    _read_calendars,
    public_holidays,
    read_frequencies,
)
from aequitas.core.gtfs_tables import CLOCK_PATTERN, FeedTables, feed_tables
from aequitas.france import network, policy, utpf
from aequitas.france.constants import FR_MODES
from aequitas.france.demographics import iris_snapshot_sha256
from aequitas.france.download import pinned_iris_polygons
from aequitas.france.environment_download import load_snapshot, parse_ademe
from aequitas.france.feed_selection import CATALOGUE_NAME, FeedSelection, select_nap_feeds
from aequitas.france.gtfs_repair import Audit, ScheduleFeed
from aequitas.france.nap_harvest import MANIFEST_NAME
from aequitas.france.network import (
    AOM_FILE_URL,
    _l93_xy,
    _sane_coords,
    load_commune_aom,
    read_route_tables,
    route_table_paths,
)
from aequitas.france.policy import (
    A7_OBSERVED_GAP,
    A7_UNKNOWN_SCOPE,
    a7_service_inputs,
    elderly_q3_threshold,
    population_weighted_median_tpc,
    ps1_scope,
    ps2_scope,
    ps3_scope,
    scheme_for_appraisal,
    top_underserved_aoms,
)
from aequitas.france.process import (
    _CALENDAR_COLUMNS,
    ARRONDISSEMENT_PARENT,
    WALK_M,
    calendar_view,
    deduplicate_trips,
    nap_cache_version,
    route_types_for,
    verify_weekday_bus_subset,
)
from aequitas.processing import route_geometry

NAP_URL = "https://transport.data.gouv.fr/"
MIN_FREE_BYTES = 5 * 1024**3
DAY_START = 6 * 3600
EVENING_START = 19 * 3600
DAY_END = 24 * 3600
OUTTURN_SCOPE = "urban_regular_bus_commercial"
# Outturn scopes written by scripts/fr_aom_outturn.py.
BUS_DEADHEAD_SCOPE = "historical_bus_km_including_deadhead"
NETWORK_DEADHEAD_SCOPE = "historical_operator_network_including_deadhead"
NETWORK_CONTEXT_SCOPE = "published_network_context"
# Whether each scope's vehicle-km include deadhead running. None: not stated.
DEADHEAD_BY_SCOPE = {
    OUTTURN_SCOPE: False,
    BUS_DEADHEAD_SCOPE: True,
    NETWORK_DEADHEAD_SCOPE: True,
}
# Bus-only boardings and vehicle-km. A multimodal or mixed-service total
# enters only after a published bus split is extracted as OUTTURN_SCOPE
# (as for Tisséo).
DEADHEAD_REASON = (
    "Reported bus-km include deadheading. Commercial bus-km or a sourced deadhead adjustment "
    "is needed for comparison with scheduled commercial bus-km."
)
MIXED_OUTTURN_SCOPES = {NETWORK_DEADHEAD_SCOPE, NETWORK_CONTEXT_SCOPE}
MIXED_OUTTURN_REASON = (
    "Reported total covers more than regular bus (multimodal, school or demand-responsive "
    "services) and the source publishes no bus split. Needs bus-only boardings and bus-km."
)
A7_PATTERN_KEYS = ["feed", "route_id", "pattern"]
SCHEME_METADATA = b"aequitas_france_schemes"
SCHEME_SECTIONS = ("a7", "j1", "j2", "j3", "ps1", "ps2", "ps3", "ps4", "ps5")
CAR_DIVERSION_REASON = (
    "Needs scope-matched published car-diversion evidence for the added service and cohort."
)
A7_TARGET_METHOD = (
    "National population-weighted median of {service} trips per capita "
    "over IRIS with population > 0"
)
ALL_DEMAND_REASON = (
    "Needs scope-matched commercial mileage and boarding outturn plus a service-response "
    "elasticity for each contributing mode."
)
MISSING_BOARDING_PATTERN = "Needs boardable weekday patterns for every IRIS with a departure gap."
PS1_COST_RANGE_REASON = "Cerema publishes a range of EUR per bus vehicle-km."
PS1_COST_INPUTS_REASON = (
    "Needs timed weekday headways in minutes and annual bus vehicle-km "
    "in below-target F-EDI decile-1 IRIS."
)
SOURCE_NOT_STORED = "source not stored locally"
# The in-memory supply join expands every stop list. Cap it and let it spill.
FEED_SUPPLY_MEMORY = "2GB"
FEED_SUPPLY_THREADS = 2
STOP_VISIT_BATCH_ROWS = 100_000
MILEAGE_COLUMNS = [
    "scheduled_km",
    "straight_line_km",
    "untraced_run_share",
    "run_share",
    "reference_km",
    "reference_run_share",
    "reference_untraced_share",
    "reference_route_parquet_km",
    "reference_straight_line_km",
]
GEO_COLUMNS = ["iris_code", "aom_id"]
# No source sets a tolerance between scheduled and commercial bus-km (FR-05c search
# trail: Cerema, UTPF, GART, DSP contracts). Commercial-scope outturn is judged on the
# scope rules alone; coverage_ratio is still reported for review.
COVERAGE_BAND_REASON = (
    "No cited tolerance between scheduled and commercial bus-km. Commercial-scope outturn "
    "is judged on scope rules only; deadhead-inclusive outturn uses deadhead_share_range."
)
# FR-05c ruling: calibration needs proven complete coverage, every network of the
# AOM linked to a feed in the FR-05b link table. No numeric threshold.
LINKS_CSV = "aom_feed_links.csv"
LINK_REQUIRED_FIELDS = ["aom_id", "network", "status"]
LINK_STATUSES = frozenset({"linked", "unlinked"})
UNLINKED_NETWORKS_REASON = (
    "Not every network of this AOM is linked to a GTFS feed in the FR-05b link table "
    "(aom_feed_links.csv), so its outturn would land on the served IRIS only. Unlinked: "
)
OUTTURN_REASON = (
    "Needs regular-bus boardings (journeys/year) and commercial bus vehicle-km/year "
    "for the same operating scope of each contributing AOM, aligned with the reference timetable."
)
UNSCOPED_ROUTE = "No reviewed regular urban bus route-to-AOM match."
# Central demand: UTPF Chiffres clés 2023 (decision 2026-12-09). TCU 2016 is sensitivity only.
UTPF_CENTRAL = "UTPF Chiffres clés 2023"
UTPF_YEAR = 2023
UTPF_SOURCE_FILE = f"utpf/{utpf.PDF_NAME}"
TCU_2016_SOURCE = "open-data-tcu-dataenq.csv"
TCU_ONLY_REASON = (
    "No UTPF 2023 network is matched to this AOM and no AOM report row is loaded, so "
    "central demand has no source. UTPF networks without an AOM match are listed in "
    "utpf_networks_without_aom. Cerema TCU 2016 is a sensitivity only (tcu_2016_* columns)."
)
ScreenKey = tuple[str, str, str, str]
# Bump for method changes outside the fingerprinted source files and profile.
APPRAISAL_METHOD_VERSION = "3"


def price_year() -> int:
    return int(parameters("france")["price_year"].value)


def rebase_euros(value: float | None, source_year: int | str) -> float | None:
    return rebase_france_euros(value, source_year, parameters("france"))


def _common_price_scheme(study: Scheme) -> Scheme:
    return common_price_scheme(study, parameters("france"))


def appraisal_method_sha256() -> str:
    profile = {key: param.model_dump(mode="json") for key, param in parameters("france").items()}
    # Hash complete modules to include shared helpers and module-level constants.
    source_paths = (
        france_prices.__file__, france_externalities.__file__, appraisal.__file__,
        policy.__file__, network.__file__, route_geometry.__file__, __file__,
    )
    source_hashes = [
        hashlib.sha256(Path(path).read_text(encoding="utf-8").encode()).hexdigest()
        for path in source_paths
    ]
    payload = json.dumps(
        [APPRAISAL_METHOD_VERSION, profile, source_hashes], sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def scheme_service_sha256(areas: pd.DataFrame) -> str:
    return iris_snapshot_sha256(
        areas,
        text=("com", "region", "urban_rural", "aom_id", "aom_name", "is_idfm"),
        numeric=(
            "lat", "lon", "population", "weekday_trips", "trips_per_capita",
            "density_level", "elderly_share", "fedi_decile",
        ),
    )


def verify_scheme_snapshot(
    path: Path, *, areas_by_mode: dict[str, pd.DataFrame], selection: FeedSelection | None = None,
) -> None:
    _verify_scheme_metadata(pq.read_metadata(path), path, areas_by_mode, selection)
    national = pq.read_table(
        path, columns=["mode", "section_id"],
        filters=[
            ("record_type", "=", "section"), ("region", "=", "all"), ("urban_rural", "=", "all"),
        ],
    )
    expected = {(mode, section) for mode in FR_MODES for section in SCHEME_SECTIONS}
    if len(national) != len(expected) or set(zip(
        national["mode"].to_pylist(), national["section_id"].to_pylist(), strict=True,
    )) != expected:
        raise ValueError(f"Incomplete France scheme screens in {path}. Rebuild both modes.")


def _verify_scheme_metadata(
    parquet: pq.FileMetaData, path: Path, areas_by_mode: dict[str, pd.DataFrame] | None,
    selection: FeedSelection | None, *, allow_bus_only: bool = False,
) -> dict[str, str] | None:
    metadata = json.loads((parquet.metadata or {}).get(SCHEME_METADATA, b"{}"))
    if metadata.get("appraisal_method_sha256") != appraisal_method_sha256():
        raise ValueError(
            f"Stale France scheme appraisal method in {path}. Rebuild schemes.parquet "
            "with the current France appraisal method and parameters."
        )
    if areas_by_mode is None:
        return None
    pins = metadata.get("service_sha256_by_mode")
    if pins is None and allow_bus_only:
        pins = {"bus": metadata.get("bus_service_sha256")}
        areas_by_mode = {mode: areas for mode, areas in areas_by_mode.items() if mode == "bus"}
    service_changed = (
        selection is not None and metadata.get("service_snapshot") != selection.service_snapshot()
    )
    if service_changed or not pins or not areas_by_mode or any(
        pins.get(mode) != scheme_service_sha256(areas) for mode, areas in areas_by_mode.items()
    ):
        raise ValueError(
            f"Stale France scheme service snapshot in {path}. Rebuild schemes.parquet "
            "from the matching warehouse service tables for both modes and NAP feeds."
        )
    return pins


def load_france_scheme_data(
    directory: Path, *, areas_by_mode: dict[str, pd.DataFrame] | None = None,
    selection: FeedSelection | None = None,
) -> dict:
    """Read exact-scope screens and reviewed Scheme records for France precompute."""
    path = directory / "france" / "schemes.parquet"
    studies: dict[SchemeKey, Scheme] = {}
    screens: dict[ScreenKey, dict] = {}
    built = path.is_file()
    if built:
        with path.open("rb") as source:
            pins = _verify_scheme_metadata(
                pq.read_metadata(source), path, areas_by_mode, selection, allow_bus_only=True,
            )
            source.seek(0)
            rows = pd.read_parquet(
                source, filters=[("record_type", "in", ["section", "appraisal_input"])]
            )
        for row in rows.itertuples(index=False):
            key = (row.region, row.urban_rural, row.mode, row.section_id)
            if row.record_type == "appraisal_input":
                study = Scheme.model_validate_json(row.stats_json)
                if (
                    study.country != "france"
                    or key != (study.region, study.urban_rural, study.mode, study.scenario)
                    or key in studies
                ):
                    raise ValueError(f"Wrong country, scope or duplicate France appraisal: {key}")
                studies[key] = _common_price_scheme(study)
            else:
                if pins is not None and not pins.get(row.mode):
                    raise ValueError(f"Unpinned France scheme screen: {key}")
                if key in screens or row.price_year != price_year():
                    raise ValueError(f"Wrong price year or duplicate France scheme screen: {key}")
                screens[key] = {
                    **json.loads(row.stats_json),
                    "unit": row.unit,
                    "value": None if pd.isna(row.value) else float(row.value),
                    "reason": None if pd.isna(row.reason) else row.reason,
                    "price_year": int(row.price_year),
                    "opening_year": int(row.opening_year),
                }
                if row.section_id == "ps1":
                    _frequency_effect_reasons(screens[key]["unavailable"])
    overrides: dict[tuple[str, str, str], dict[str, Scheme]] = {}
    for key, study in load_schemes(directory, "france").items():
        study = _common_price_scheme(study)
        embedded = studies.get(key)
        if embedded != study:
            # Screens built before this review may use an older study or scheduled supply.
            scope, scenario = key[:3], key[3]
            dependent = ("ps1", "j1", "j2", "j3") if scenario == "ps1" else (scenario,)
            reason = (
                "scheme screen uses a superseded reviewed appraisal" if embedded is not None
                else "scheme screen predates the reviewed appraisal"
            )
            for section in dependent:
                screen_key = (*scope, section)
                if screen_key in screens:
                    screens[screen_key] = {
                        "value": None, "reason": reason, "unavailable": {"value": reason},
                    }
            overrides.setdefault(scope, {})[scenario] = study
        studies[key] = study
    for key, screen in screens.items():
        if key[3] == "ps5":
            _refresh_comparison(screen, overrides.get(key[:3], {}))
    return {
        "bus_appraisals": studies,
        "scheme_screens": screens,
        "scheme_screens_built": built,
    }


def sample_week(reference_date: str) -> pd.DatetimeIndex:
    """Use one common non-holiday Monday–Sunday week for every feed."""
    reference = pd.Timestamp(reference_date)
    if reference.dayofweek >= 5:
        raise ValueError("The GTFS reference date must be a weekday")
    week = pd.date_range(reference - pd.Timedelta(days=reference.dayofweek), periods=7)
    if any(day.date() in public_holidays("france", day.year) for day in week):
        raise ValueError("The representative week contains a French public holiday")
    return week


def _trip_shape_km(
    source: ZipFile, member: str, store: FeedTables, visits: pd.DataFrame,
) -> pd.Series:
    db = store.db
    with store.csv_rows(source, member) as fields:
        if not {"shape_id", "shape_pt_sequence", "shape_pt_lat", "shape_pt_lon"} <= fields:
            return pd.Series(dtype=float)
        distance = "shape_dist_traveled" if "shape_dist_traveled" in fields else "NULL::VARCHAR"
        shapes = db.execute(f"""
            SELECT shape_id, try_cast(shape_pt_sequence AS DOUBLE) AS sequence,
                   try_cast(shape_pt_lat AS DOUBLE) AS lat,
                   try_cast(shape_pt_lon AS DOUBLE) AS lon, {distance} AS shape_dist_traveled
            FROM csv_rows SEMI JOIN bus_trips USING (shape_id)
            WHERE nullif(shape_id, '') IS NOT NULL
        """).df()
    if shapes.empty:
        return pd.Series(dtype=float)
    shapes["lat"], shapes["lon"] = _sane_coords(shapes["lat"], shapes["lon"])
    db.register("available_shapes", shapes[["shape_id"]].drop_duplicates())
    try:
        trips = db.execute("""
            SELECT trip_id, shape_id, route_type
            FROM bus_trips SEMI JOIN available_shapes USING (shape_id)
        """).df().set_index("trip_id").join(
            visits.set_index("trip_id")["chord_km"].rename("seq_length_km"), how="inner",
        )
        calls = db.execute("""
            SELECT trip_id, seq AS sequence, lat, lon, shape_dist_traveled,
                   arrival, seconds AS departure
            FROM visit_rows SEMI JOIN (
                SELECT trip_id FROM bus_trips SEMI JOIN available_shapes USING (shape_id)
            ) USING (trip_id)
        """).df()
    finally:
        db.unregister("available_shapes")
    for frame in (shapes, calls):
        frame["shape_dist_traveled"] = frame["shape_dist_traveled"].fillna("")
        frame["distance"] = network._published_shape_distance(frame)
        frame[["x", "y"]] = _l93_xy(frame["lat"].to_numpy(float), frame["lon"].to_numpy(float))
    trips["shape_km"] = np.nan
    trips["shape_rejection_reason"] = pd.Series(pd.NA, index=trips.index, dtype="string")
    network._shape_lengths(trips, shapes, calls)
    return trips["shape_km"]


def _stop_visits(
    source: ZipFile,
    member: str,
    store: FeedTables,
    stops: pd.DataFrame,
    shapes_member: str | None = None,
) -> pd.DataFrame:
    db = store.db
    db.register("located_stops", stops.reset_index().astype({"stop_id": "string"}))
    with store.csv_rows(source, member) as fields:
        if not {"stop_id", "trip_id", "stop_sequence"} <= fields:
            return pd.DataFrame()
        clocks = [col for col in ("departure_time", "arrival_time") if col in fields]
        clock = (
            "coalesce(nullif(departure_time, ''), arrival_time)"
            if len(clocks) == 2
            else clocks[0]
            if clocks
            else "NULL::VARCHAR"
        )
        pickup = (
            "coalesce(nullif(v.pickup_type, ''), '0') = '0'" if "pickup_type" in fields else "true"
        )
        pickup_col = "pickup_type" if "pickup_type" in fields else "NULL::VARCHAR AS pickup_type"
        arrival_override = "NULL::VARCHAR"
        distance = "NULL::VARCHAR"
        if shapes_member is not None:
            if len(clocks) == 2:
                # The departure parser also covers missing or identical arrivals.
                arrival_override = (
                    f"CASE WHEN nullif(arrival_time, '') <> {clock} THEN arrival_time END"
                )
            if "shape_dist_traveled" in fields:
                distance = "shape_dist_traveled"
        db.execute("DROP TABLE IF EXISTS visit_raw")
        db.execute("DROP TABLE IF EXISTS visit_rows")
        db.execute(f"""
            CREATE TABLE visit_raw AS
            SELECT trip_id, stop_id, try_cast(stop_sequence AS DOUBLE) AS seq, visit_order,
                   {pickup.replace("v.pickup_type", "pickup_type")} AS boardable,
                   try_cast(t.h AS INTEGER) * 3600 + try_cast(t.m AS INTEGER) * 60
                       + try_cast(t.s AS INTEGER) AS seconds,
                   CASE WHEN a IS NULL THEN seconds ELSE
                       try_cast(a.h AS DOUBLE) * 3600 + try_cast(a.m AS DOUBLE) * 60
                           + try_cast(a.s AS DOUBLE)
                   END AS arrival, shape_dist_traveled
            FROM (
                SELECT trip_id, stop_id, stop_sequence, visit_order, {pickup_col},
                       {distance} AS shape_dist_traveled,
                       regexp_extract({clock}, '{CLOCK_PATTERN}', ['h', 'm', 's']) AS t,
                       regexp_extract({arrival_override}, '{CLOCK_PATTERN}', ['h', 'm', 's']) AS a
                FROM (SELECT *, row_number() OVER () AS visit_order FROM csv_rows)
                SEMI JOIN bus_trips USING (trip_id)
            )
        """)
    db.execute("SET preserve_insertion_order = false")
    # Ordered aggregates buffer input outside the external sort. Bound that
    # input by visit count, keeping all rows for each trip in the same batch.
    db.execute("""
        CREATE TABLE visit_rows AS
        WITH sizes AS (
            SELECT trip_id, count(*) AS n FROM visit_raw GROUP BY trip_id
        ), batches AS (
            SELECT trip_id, (sum(n) OVER (ORDER BY trip_id) - n) // ? AS batch
            FROM sizes
        )
        SELECT v.*, s.lat, s.lon, b.batch
        FROM visit_raw v
        JOIN batches b USING (trip_id)
        LEFT JOIN located_stops s USING (stop_id)
        ORDER BY b.batch
    """, [STOP_VISIT_BATCH_ROWS])
    db.execute("DROP TABLE visit_raw")
    query = """
        SELECT trip_id, count(*) AS n_stops,
               list(stop_id ORDER BY seq, stop_id, seconds, boardable) AS stops,
               list(seconds ORDER BY seq, stop_id, seconds, boardable) AS seconds,
               list(boardable ORDER BY seq, stop_id, seconds, boardable) AS boardable,
               first(lat ORDER BY seq, stop_id, seconds, boardable) AS first_lat,
               first(lon ORDER BY seq, stop_id, seconds, boardable) AS first_lon,
               last(lat ORDER BY seq, stop_id, seconds, boardable) AS last_lat,
               last(lon ORDER BY seq, stop_id, seconds, boardable) AS last_lon,
               first(seconds ORDER BY seq, stop_id, seconds, boardable)
                   FILTER (WHERE seconds IS NOT NULL) AS anchor,
               last(seconds ORDER BY seq, stop_id, seconds, boardable)
                   FILTER (WHERE seconds IS NOT NULL) AS last_clock
        FROM visit_rows WHERE batch = ? GROUP BY trip_id ORDER BY trip_id
    """
    batches = db.execute("SELECT DISTINCT batch FROM visit_rows ORDER BY batch").fetchall()
    visits = []
    stop_lengths = []
    for batch in batches:
        visits.append(db.execute(query, batch).to_arrow_table())
        # Keep source order for tied sequences, as in the network scan.
        calls = db.execute("""
            SELECT trip_id, seq, lat, lon FROM visit_rows
            WHERE batch = ? AND isfinite(seq) ORDER BY visit_order
        """, batch).df()
        if not calls.empty:
            lengths = network._partials(
                calls["trip_id"], calls["seq"].to_numpy(),
                calls["lat"].to_numpy(), calls["lon"].to_numpy(),
            ).set_index("key")["length_km"]
            stop_lengths.append(lengths.where(lengths.gt(0)))
    # Keep list columns as compact Arrow buffers. Converting to object dtype
    # would allocate a Python object for every GTFS visit across the feed.
    result = pa.concat_tables(visits).to_pandas(
        types_mapper=lambda dtype: pd.ArrowDtype(dtype) if pa.types.is_list(dtype) else None
    ) if visits else pd.DataFrame()
    if not result.empty:
        result["chord_km"] = (
            result["trip_id"].map(pd.concat(stop_lengths)) if stop_lengths else np.nan
        )
        if shapes_member is not None:
            shape_km = _trip_shape_km(source, shapes_member, store, result)
            result["shape_km"] = result["trip_id"].map(shape_km)
    db.execute("DROP TABLE visit_rows")
    db.execute("SET preserve_insertion_order = true")
    return result


def _prepare_calendar_tables(source: ScheduleFeed, audit: Audit) -> dict[str, str]:
    """Normalize ragged calendar rows and report tables without a usable header."""
    reasons = {}
    for table, required in _CALENDAR_COLUMNS.items():
        if table not in source.members:
            continue
        member = source.members[table]
        with source.open(member) as stream:
            try:
                header = next(csv.reader([stream.readline().decode("utf-8-sig")], strict=True))
            except UnicodeDecodeError:
                reasons[table] = "invalid UTF-8"
                continue
            except csv.Error:
                reasons[table] = "invalid CSV"
                continue
            if not header or (len(header) == 1 and not header[0].strip()):
                reasons[table] = "no header"
            elif missing := sorted(required - set(header)):
                reasons[table] = "missing " + ", ".join(missing)
            elif len(set(header)) != len(header):
                reasons[table] = "duplicate columns"
            if table in reasons:
                continue

            rows = []
            padded = rejected = empty_surplus = 0
            # GTFS records occupy one line. An unclosed quote must leave later records readable.
            for line in stream:
                try:
                    row = next(csv.reader([line.decode("utf-8")], strict=True))
                except (csv.Error, UnicodeDecodeError):
                    rejected += 1
                    continue
                if not row:
                    continue
                if len(row) > len(header):
                    if any(value.strip() for value in row[len(header) :]):
                        rejected += 1
                        continue
                    empty_surplus += 1
                    row = row[: len(header)]
                elif len(row) < len(header):
                    padded += 1
                    row.extend([""] * (len(header) - len(row)))
                rows.append(row)
        if padded:
            audit.setdefault("padded_calendar_rows", {})[table] = padded
        if rejected:
            audit.setdefault("rejected_calendar_rows", {})[table] = rejected
        if empty_surplus:
            audit.setdefault("surplus_empty_fields", {})[table] = empty_surplus
        if padded or rejected or empty_surplus:
            source._repaired[member] = pd.DataFrame(rows, columns=header, dtype=str)
    return reasons


def read_feed(
    path: Path,
    week: pd.DatetimeIndex,
    *,
    mode: str = "bus",
    reference_day: int | None = None,
    route_lengths: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Read fixed-stop schedules, retaining an unknown distance when geometry is absent.

    The archive is read through the shared conservative GTFS repair, as for
    reach: a trip ID listed with different routes or services is quarantined
    and the feed's other trips are kept. ``attrs["repair_audit"]`` counts
    every repaired row. Calendar tables with usable headers keep their readable
    rows. ``ignored_calendar_tables`` records tables without usable headers.
    """
    if mode not in FR_MODES:
        raise ValueError(f"Unknown France scheme mode: {mode}")
    service = "bus" if mode == "bus" else "public transport"
    with ScheduleFeed(path) as source, feed_tables(source) as store:
        names = source.members
        if not {"trips.txt", "routes.txt", "stop_times.txt"} <= names.keys():
            raise ValueError("missing routes, trips or stop times")
        audit: Audit = {}
        # Repair needs the calendar columns, so hide tables without usable headers.
        malformed = _prepare_calendar_tables(source, audit)
        if malformed:
            audit["ignored_calendar_tables"] = dict(malformed)
        # Agency repair can set the same audit key.
        calendar_surplus = audit.pop("surplus_empty_fields", {})
        hidden = {table: source.members.pop(table) for table in malformed}
        try:
            source.repair(audit)
        except KeyError as exc:
            # The repair reads stops.txt (and named columns) unconditionally.
            # Without them the feed has no locatable stop, so it is excluded.
            empty = pd.DataFrame()
            empty.attrs.update(
                route_ids=[], excluded_reason=f"missing {exc.args[0]}", repair_audit=audit
            )
            return empty, pd.DataFrame(columns=["lat", "lon"])
        finally:
            source.members.update(hidden)
            if calendar_surplus:
                audit.setdefault("surplus_empty_fields", {}).update(calendar_surplus)
        calendar_names = {"calendar.txt", "calendar_dates.txt"}
        with calendar_view(source, ignored=malformed) as (calendar_source, unusable):
            calendar, exceptions = _read_calendars(calendar_source)
            active: dict[str, int] = {}
            for index, day in enumerate(week):
                for service in _active_service_ids(calendar, exceptions, day):
                    active[service] = active.get(service, 0) | (1 << index)
            frequencies = read_frequencies(calendar_source)
        exclusion = (
            "no calendar tables"
            if not calendar_names.intersection(names)
            else "no usable calendar tables"
            if not calendar_names.intersection(set(names) - set(unusable))
            else None
        )
        db = store.db
        db.execute("SET threads = 1")
        feed_routes = store.text_table(source, names["routes.txt"]).df()
        db.register(
            "service_masks",
            pd.DataFrame(active.items(), columns=["service_id", "days"]).astype(
                {"service_id": "string", "days": "int64"}
            ),
        )
        with store.csv_rows(source, names["trips.txt"]) as fields:
            shape = "shape_id" if "shape_id" in fields else "NULL::VARCHAR AS shape_id"
            types = ", ".join(map(str, sorted(route_types_for(mode))))
            db.execute(f"""
                CREATE TABLE bus_trips AS
                SELECT t.trip_id, t.route_id, {shape}, m.days,
                       try_cast(r.route_type AS INTEGER) AS route_type
                FROM csv_rows t
                LEFT JOIN service_masks m USING (service_id) JOIN routes r USING (route_id)
                WHERE try_cast(r.route_type AS INTEGER) IN ({types})
            """)
        trips = db.table("bus_trips").df()
        route_ids = sorted(trips["route_id"].dropna().unique())
        bus_routes = sorted(trips.loc[
            trips["route_type"].isin(route_types_for("bus")), "route_id",
        ].unique())
        if trips.empty:
            trips.attrs.update(route_ids=route_ids, repair_audit=audit)
            return trips, pd.DataFrame()
        if trips["trip_id"].isna().any() or trips["trip_id"].duplicated().any():
            raise ValueError(f"non-unique or missing {service} trip identifier")
        stops = pd.DataFrame(columns=["stop_id", "lat", "lon"])
        if "stops.txt" in names:
            store.text_table(source, names["stops.txt"])
            stops = (
                db.execute("""
                SELECT stop_id, try_cast(stop_lat AS DOUBLE) AS lat,
                       try_cast(stop_lon AS DOUBLE) AS lon
                FROM stops
            """)
                .df()
                .drop_duplicates("stop_id")
            )
        stops = stops.set_index("stop_id")
        stops["lat"], stops["lon"] = _sane_coords(
            stops["lat"].to_numpy(float), stops["lon"].to_numpy(float)
        )
        active_trips = trips["days"].notna()
        if reference_day is not None:
            observed = (trips["days"].fillna(0).astype(int) & (1 << reference_day)).ne(0)
            if not observed.any():
                exclusion = exclusion or f"no {service} service on reference date"
        elif not active_trips.any():
            exclusion = exclusion or f"no {service} service in representative week"
        if exclusion is None:
            db.execute("DELETE FROM bus_trips WHERE days IS NULL")
        shapes_member = None
        if exclusion is None and trips.loc[active_trips, "shape_id"].fillna("").ne("").any():
            shapes_member = names.get("shapes.txt")
        visits = _stop_visits(source, names["stop_times.txt"], store, stops, shapes_member)
        if exclusion or visits.empty:
            if not visits.empty:
                stops = stops.loc[stops.index.isin(visits["stops"].explode())]
            empty = pd.DataFrame()
            empty.attrs.update(
                route_ids=route_ids,
                bus_routes=bus_routes,
                excluded_reason=exclusion or f"no usable {service} stop times",
                repair_audit=audit,
            )
            return empty, stops
        trips = trips.loc[active_trips].astype({"days": "int64"})
        classification = _classify_cost_routes(feed_routes, path.stem)
        for field in classification:
            trips[field] = trips["route_id"].map(classification[field])
        trips = trips.merge(
            visits, on="trip_id", how="left", validate="one_to_one", indicator=True,
        )
        # A trip with no stop_times row calls nowhere: it is not a scheduled run and adds no
        # run, km or untraced share (DECISIONS 2026-12-12, FR-10 d2).
        no_calls = trips.pop("_merge").eq("left_only")
        if no_calls.any():
            audit["trips_without_stop_times"] = {"trips.txt": int(no_calls.sum())}
        trips = trips.loc[~no_calls].reset_index(drop=True)
        lengths = (
            trips.pop("shape_km") if "shape_km" in trips else pd.Series(np.nan, index=trips.index)
        )
        stop_km = trips["chord_km"]
        trace_ok = lengths.gt(0)
        trips["length_km"] = lengths.where(trace_ok, stop_km)
        trips["length_source"] = np.select(
            [trace_ok, stop_km.notna()], ["shape", "straight_line"], default=None
        )
        if route_lengths is not None:
            # A route-level representative distance is a fallback for a run
            # with neither a usable trip trace nor a measured stop path.
            fallback = trips["route_id"].map(route_lengths["length_km"])
            missing = trips["length_km"].isna() & fallback.notna()
            trips.loc[missing, "length_km"] = fallback[missing]
            trips.loc[missing, "length_source"] = trips.loc[missing, "route_id"].map(
                route_lengths["length_source"]
            )
        trips["shifts"] = [
            [
                start - int(anchor) if pd.notna(anchor) else None
                for window in frequencies[trip]
                for start in range(window.start, window.end, window.headway)
            ]
            if trip in frequencies
            else [0]
            for trip, anchor in zip(trips["trip_id"], trips["anchor"], strict=True)
        ]
        result = trips.sort_values("trip_id").reset_index(drop=True)
        result.attrs.update(route_ids=route_ids, bus_routes=bus_routes, repair_audit=audit)
        if result.empty:
            result.attrs["excluded_reason"] = f"no usable {service} stop times"
        return result, stops


@dataclass
class IrisLocator:
    """IGN IRIS polygons in Lambert-93. Deterministic tie-break for points on borders."""

    codes: np.ndarray
    tree: shapely.STRtree

    @classmethod
    def load(cls, path: Path) -> IrisLocator:
        polygons = pd.read_parquet(path, columns=["code_iris", "geometry"]).sort_values("code_iris")
        return cls(
            polygons["code_iris"].to_numpy(),
            shapely.STRtree(shapely.from_wkb(polygons["geometry"])),
        )

    def locate(self, stops: pd.DataFrame) -> pd.Series:
        placed = stops.dropna(subset=["lat", "lon"])
        points = shapely.points(_l93_xy(placed["lat"].to_numpy(), placed["lon"].to_numpy()))
        point, area = self.tree.query(points, predicate="intersects")
        matched = pd.Series(self.codes[area], index=placed.index[point]).sort_values()
        return matched[~matched.index.duplicated()].reindex(stops.index)


def _runs(trips: pd.DataFrame, feed: str) -> pd.DataFrame:
    fields = [
        "trip_id",
        "days",
        "route_type",
        "n_stops",
        "first_lat",
        "first_lon",
        "last_lat",
        "last_lon",
        "anchor",
        "last_clock",
        "shifts",
    ]
    dims = trips[fields].explode("shifts", ignore_index=False)
    dims.index.name = "trip_row"
    dims = dims.reset_index()
    dims["feed"] = feed
    # Retain separately expanded trips with the same source identifier during deduplication.
    dims["trip_id"] = dims["trip_id"] + ":" + dims.groupby("trip_row").cumcount().astype(str)
    seconds = pd.to_numeric(dims.pop("shifts"), errors="coerce")
    dims["first_dep_min"] = (dims.pop("anchor") + seconds) // 60
    dims["last_dep_min"] = (dims.pop("last_clock") + seconds) // 60
    return dims.assign(weight=1)


def _deduplicated_weights(runs: pd.DataFrame, year: int, reference_day: int) -> pd.DataFrame:
    days = pd.date_range(f"{year}-01-01", f"{year}-12-31")
    counts = days.dayofweek.value_counts()
    # GTFS calendars frequently share activation sets across several weekdays.
    groups: dict[bytes, tuple[np.ndarray, int, bool]] = {}
    for day in range(7):
        mask = (runs["days"].to_numpy() & (1 << day)) != 0
        key = mask.tobytes()
        _, weight, ref = groups.get(key, (mask, 0, False))
        groups[key] = (mask, weight + int(counts[day]), ref or day == reference_day)
    annual = np.zeros(len(runs), dtype=np.int64)
    reference = np.zeros(len(runs), dtype=bool)
    for mask, weight, ref in groups.values():
        active = runs.loc[mask].assign(weekday=True, saturday=False, sunday=False)
        if active.empty:
            continue
        marked, _ = deduplicate_trips(active)
        kept = marked.index[~marked["dup_weekday"]]
        annual[kept] += weight
        if ref:
            reference[kept] = True
    result = runs[["feed", "trip_row"]].copy()
    result["annual"] = annual
    result["reference"] = reference
    return result


def _feed_supply(
    trips: pd.DataFrame | Path,
    stop_iris: pd.DataFrame,
    weights: pd.DataFrame,
    routes: pd.DataFrame,
    *,
    mode: str = "bus",
    scratch: Path | None = None,
    catchments: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Measure mileage, headways and reference-day boarding patterns."""
    config: dict[str, str | int] = {
        "memory_limit": FEED_SUPPLY_MEMORY,
        "threads": FEED_SUPPLY_THREADS,
    }
    if scratch is not None:
        spill = scratch / "duckdb_feed_supply"
        spill.mkdir(parents=True, exist_ok=True)
        config["temp_directory"] = str(spill)
    with duckdb.connect(config=config) as db:
        if isinstance(trips, Path):
            db.from_parquet(str(trips)).create_view("feed_trips")
        else:
            db.register("feed_trips", trips.rename_axis("trip_row").reset_index())
        db.register("run_weights", weights)
        db.register("scoped_routes", routes.astype({"route_id": "string", "aom_id": "string"}))
        db.register("locations", stop_iris.astype({"stop_id": "string", "iris_code": "string"}))
        bus_types = ", ".join(map(str, sorted(route_types_for("bus"))))
        db.execute(f"""
            CREATE TEMP VIEW trip_rows AS
            SELECT t.*, w.annual, w.reference, r.aom_id
            FROM feed_trips t
            JOIN (
                SELECT trip_row, sum(annual) AS annual, sum(reference::INT) AS reference
                FROM run_weights GROUP BY trip_row
            ) w USING (trip_row)
            LEFT JOIN scoped_routes r ON t.route_id = r.route_id AND t.route_type IN ({bus_types})
        """)
        route_type = "route_type" if mode == "all" else "3 AS route_type"
        # Historical synthetic inputs can omit the network classification.
        network_type = (
            "network_type"
            if "network_type" in db.table("feed_trips").columns else "'unknown' AS network_type"
        )
        supply = db.execute(f"""
            WITH shares AS (
                SELECT route_id, aom_id, {route_type}, cost_mode, {network_type},
                       length_km, length_source,
                       unnest(coalesce(stops::VARCHAR[], [NULL])) AS stop_id,
                       annual / greatest(coalesce(len(stops), 1), 1) AS run_share,
                       reference / greatest(coalesce(len(stops), 1), 1) AS ref_share
                FROM trip_rows WHERE annual > 0
            )
            SELECT iris_code, aom_id, route_type, cost_mode, network_type,
                   sum(run_share * length_km) AS scheduled_km,
                   sum(CASE WHEN length_source IN ('straight_line', 'route_stop_sequence')
                            THEN run_share * length_km
                            WHEN length_km IS NOT NULL THEN 0 END) AS straight_line_km,
                   sum(CASE WHEN length_km IS NULL THEN run_share ELSE 0 END) AS untraced_run_share,
                   sum(run_share) AS run_share,
                   sum(ref_share * length_km) AS reference_km,
                   sum(ref_share) AS reference_run_share,
                   sum(CASE WHEN length_km IS NULL THEN ref_share ELSE 0 END)
                       AS reference_untraced_share,
                   sum(CASE WHEN length_source IN ('route_shapes', 'route_stop_sequence')
                            THEN ref_share * length_km ELSE 0 END) AS reference_route_parquet_km,
                   sum(CASE WHEN length_source IN ('straight_line', 'route_stop_sequence')
                            THEN ref_share * length_km ELSE 0 END) AS reference_straight_line_km
            FROM shares LEFT JOIN locations USING (stop_id)
            GROUP BY iris_code, aom_id, route_type, cost_mode, network_type
        """).df()
        ref = weights.loc[weights["reference"], ["trip_row"]].copy()
        # Recover the ordinal before filtering so frequency departures retain their clock offset.
        order = weights.groupby("trip_row").cumcount()
        ref["shift_index"] = order.loc[ref.index] + 1
        db.register("reference_runs", ref)
        gaps = db.execute(f"""
            WITH times AS (
                SELECT route_id, aom_id, list_extract(stops, -1) AS destination,
                       unnest(stops::VARCHAR[]) AS stop_id, unnest(boardable) AS boardable,
                       unnest(seconds) + list_extract(shifts, shift_index) AS clock,
                       generate_subscripts(stops, 1) < len(stops) AS has_onward_stop
                FROM trip_rows JOIN reference_runs USING (trip_row)
            ), periods AS (
                SELECT DISTINCT route_id, aom_id, destination, stop_id, clock,
                                clock >= {EVENING_START} AS evening
                FROM times WHERE clock >= {DAY_START} AND clock < {DAY_END}
                             AND boardable AND has_onward_stop
            ), gaps AS (
                SELECT *, (clock - lag(clock) OVER (
                    PARTITION BY route_id, destination, stop_id, evening ORDER BY clock
                )) / 60 AS gap
                FROM periods
            )
            SELECT l.iris_code, g.stop_id, g.aom_id, g.evening, avg(gap) AS headway,
                   count(gap) AS intervals
            FROM gaps g JOIN locations l USING (stop_id)
            WHERE l.iris_code IS NOT NULL
            GROUP BY l.iris_code, g.route_id, g.aom_id, g.destination, g.stop_id, g.evening
        """).df()
        patterns = pd.DataFrame()
        if catchments is not None and not catchments.empty:
            db.register("catchments", catchments)
            patterns = db.execute(f"""
                WITH patterns AS (
                    SELECT route_id, route_type, cost_mode, {network_type}, stops, boardable,
                           sum(reference)::BIGINT AS weekday_runs,
                           CASE WHEN count(length_km) = count(*) THEN
                               sum(reference * length_km) / sum(reference)
                           END AS length_km,
                           bool_or(length_source IN ('route_shapes', 'route_stop_sequence'))
                               AS uses_route_parquet,
                           bool_or(length_source IN ('straight_line', 'route_stop_sequence'))
                               AS uses_stop_distances
                    FROM trip_rows
                    WHERE reference > 0 AND len(stops) > 1
                    GROUP BY ALL
                ), calls AS (
                    SELECT route_id, route_type, cost_mode, network_type, pattern, weekday_runs,
                           length_km, uses_route_parquet, uses_stop_distances,
                           unnest(list_filter(stops, (stop, i) ->
                               stop IS NOT NULL AND boardable[i] AND i < len(stops))) AS stop_id
                    FROM (
                        SELECT *, row_number() OVER (ORDER BY route_id, stops, boardable) AS pattern
                        FROM patterns
                    )
                )
                SELECT iris_code, route_id, route_type, cost_mode, network_type, pattern,
                       weekday_runs, length_km, uses_route_parquet, uses_stop_distances,
                       count(*) AS boardable_stops
                FROM calls JOIN catchments USING (stop_id)
                GROUP BY ALL
            """).df()
    return supply, gaps, patterns


def _sum_supply(frame: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    return frame.groupby(keys, dropna=False, as_index=False)[MILEAGE_COLUMNS].sum(min_count=1)


def route_fallback_inputs(selection: FeedSelection, polygon_sha256: str) -> dict:
    return {
        "service_snapshot": selection.service_snapshot(),
        "polygon_sha256": polygon_sha256,
        "nap_cache_version": nap_cache_version(),
    }


def read_route_lengths(
    processed: Path, mode: str, fingerprint: str | None,
) -> dict[str, pd.DataFrame]:
    """Read route lengths only from the matching, complete network generation."""
    tables = read_route_tables(processed.parent, mode, fingerprint) if fingerprint else None
    if tables is None:
        return {}
    lengths = tables.route_geometries[["feed", "route_id", "length_km", "length_source"]].copy()
    # The route builder prefixes each raw ID with the feed identifier.
    lengths["route_id"] = [
        route.removeprefix(f"{feed}:")
        for feed, route in zip(lengths["feed"], lengths["route_id"], strict=True)
    ]
    known = lengths["length_source"].map(
        {"shapes": "route_shapes", "stop_sequence": "route_stop_sequence"}
    )
    km = pd.to_numeric(lengths["length_km"], errors="coerce")
    valid = (
        known.notna()
        & km.between(0, np.inf, inclusive="neither")
        & ~lengths.duplicated(["feed", "route_id"], keep=False)
    )
    return {
        feed: frame.set_index("route_id")[["length_km", "length_source"]]
        for feed, frame in lengths.assign(length_km=km, length_source=known)[valid].groupby("feed")
    }


def collect_supply(
    paths: Sequence[Path],
    locator: IrisLocator,
    route_scope: pd.DataFrame,
    week: pd.DatetimeIndex,
    year: int,
    reference_day: int,
    scratch: Path,
    *,
    mode: str = "bus",
    route_lengths: dict[str, pd.DataFrame] | None = None,
    access_areas: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, dict]:
    dimensions, failures, excluded_feeds, excluded_mileage, route_inventory = [], {}, {}, [], []
    repairs: dict[str, Audit] = {}
    inactive = 0
    centroid_tree = None
    if access_areas is not None and {"lat", "lon"} <= set(access_areas):
        centroids = access_areas.dropna(subset=["lat", "lon"])
        centroid_codes = centroids["iris_code"].to_numpy()
        centroid_tree = cKDTree(_l93_xy(centroids["lat"].to_numpy(), centroids["lon"].to_numpy()))
    scoped_routes = route_scope[route_scope["aom_id"].fillna("").ne("")]
    if "feed_sha256" in scoped_routes:
        feed_hash = scoped_routes.groupby("feed")["feed_sha256"].agg(set).to_dict()
        for path in paths:
            expected = feed_hash.get(path.stem)
            if expected and expected != {_sha256(path)}:
                raise ValueError(
                    f"{path.name} changed since the reviewed route crosswalk was built"
                )
    aom_by_route = scoped_routes.set_index(["feed", "route_id"])["aom_id"].to_dict()
    reasons = (
        route_scope.set_index(["feed", "route_id"])["scope_reason"].to_dict()
        if "scope_reason" in route_scope
        else {}
    )
    for index, path in enumerate(paths, 1):
        if shutil.disk_usage(scratch).free < MIN_FREE_BYTES:
            raise OSError("France schemes require at least 5 GiB of free disk space")
        try:
            trips, stops = read_feed(
                path,
                week,
                mode=mode,
                reference_day=reference_day,
                route_lengths=(route_lengths or {}).get(path.stem),
            )
        except (duckdb.OutOfMemoryException, duckdb.IOException):
            raise
        except (
            BadZipFile,
            ValueError,
            duckdb.Error,
            pd.errors.ParserError,
            UnicodeError,
        ) as exc:
            failures[path.name] = str(exc).splitlines()[0]
            continue
        if trips.attrs.get("repair_audit"):
            repairs[path.name] = trips.attrs["repair_audit"]
        bus_routes = set(trips.attrs.get("bus_routes", ()))
        for route in trips.attrs["route_ids"]:
            aom = aom_by_route.get((path.stem, route)) if route in bus_routes else None
            route_inventory.append(
                {
                    "feed": path.stem,
                    "route_id": route,
                    "aom_id": aom,
                    "scope": "unscoped" if aom is None else OUTTURN_SCOPE,
                    "scope_reason": reasons.get(
                        (path.stem, route),
                        UNSCOPED_ROUTE if mode == "bus" else "No reviewed route-to-AOM match.",
                    )
                    if aom is None
                    else None,
                }
            )
        if trips.empty:
            reason = trips.attrs.get("excluded_reason")
            if reason:
                excluded_feeds[path.name] = reason
                iris_codes = locator.locate(stops).dropna().unique() if not stops.empty else []
                excluded_mileage.extend(
                    {
                        "iris_code": iris,
                        "aom_id": None,
                        "excluded_feed": path.name,
                        "mileage_reason": reason,
                    }
                    for iris in iris_codes
                )
            else:
                inactive += 1
            continue
        located = locator.locate(stops).rename("iris_code").reset_index()
        trips.assign(trip_row=trips.index).to_parquet(scratch / f"{path.stem}.parquet", index=False)
        located.to_parquet(scratch / f"{path.stem}_stops.parquet", index=False)
        dimensions.append(_runs(trips, path.stem))
        if centroid_tree is not None:
            placed = stops.dropna(subset=["lat", "lon"])
            nearby = centroid_tree.query_ball_point(
                _l93_xy(placed["lat"].to_numpy(), placed["lon"].to_numpy()), r=WALK_M
            )
            catchments = pd.DataFrame(
                ((stop, centroid_codes[i]) for stop, indices in
                 zip(placed.index, nearby, strict=True) for i in indices),
                columns=["stop_id", "iris_code"],
            )
            catchments.to_parquet(scratch / f"{path.stem}_catchments.parquet", index=False)
        if index % 50 == 0:
            logger.info("Scanned {}/{} NAP archives", index, len(paths))
    weights = (
        _deduplicated_weights(pd.concat(dimensions, ignore_index=True), year, reference_day)
        if dimensions
        else pd.DataFrame(columns=["feed", "annual"])
    )
    del dimensions
    supply, gaps, boarding_patterns = [], [], []
    for index, (feed, rows) in enumerate(weights.groupby("feed", sort=False), 1):
        routes = scoped_routes.loc[scoped_routes["feed"].eq(feed), ["route_id", "aom_id"]]
        mileage, headways, patterns = _feed_supply(
            scratch / f"{feed}.parquet",
            pd.read_parquet(scratch / f"{feed}_stops.parquet"),
            rows,
            routes,
            mode=mode,
            scratch=scratch,
            catchments=pd.read_parquet(scratch / f"{feed}_catchments.parquet")
            if centroid_tree is not None else None,
        )
        supply.append(mileage)
        gaps.append(headways)
        if not patterns.empty:
            boarding_patterns.append(patterns.assign(feed=feed))
        if index % 50 == 0:
            logger.info(
                "Measured supply for {}/{} active NAP archives", index, weights["feed"].nunique()
            )
    dimensions = [*GEO_COLUMNS, "route_type", "cost_mode", "network_type"]
    measured = (
        _sum_supply(pd.concat(supply), dimensions)
        if supply
        else pd.DataFrame(columns=[*dimensions, *MILEAGE_COLUMNS], dtype=float)
    )
    if excluded_mileage:
        excluded = pd.DataFrame(excluded_mileage).reindex(
            columns=[*measured.columns, "excluded_feed", "mileage_reason"]
        )
        measured = (
            excluded if measured.empty else pd.concat([measured, excluded], ignore_index=True)
        )
    return (
        measured,
        pd.concat(gaps, ignore_index=True)
        if gaps
        else pd.DataFrame(
            {
                "iris_code": pd.Series(dtype=str),
                "aom_id": pd.Series(dtype=str),
                "evening": pd.Series(dtype=bool),
                "headway": pd.Series(dtype=float),
                "intervals": pd.Series(dtype=int),
            }
        ),
        pd.concat(boarding_patterns, ignore_index=True) if boarding_patterns else pd.DataFrame(),
        {
            "feed_count": len(paths),
            "active_feeds": int(weights["feed"].nunique()),
            "inactive_or_no_bus" if mode == "bus" else "inactive_or_no_service": inactive,
            "feeds_failed": failures,
            "excluded_feeds": excluded_feeds,
            "gtfs_repairs": repairs,
            "route_scope": route_inventory,
            "annual_scheduled_runs": int(weights["annual"].sum()),
        },
    )


def read_network_links(processed: Path) -> dict[str, list[str]]:
    """AOM SIREN -> its networks not linked to a GTFS feed in the FR-05b link table.

    ``aom_feed_links.csv`` (written by ``scripts/fr_aom_outturn.py``) has one row per
    linked feed, or one ``unlinked`` row with the search trail, for each network of a
    calibratable AOM. AOMs absent from the table are scoped by the reviewed per-route
    rules in ``bus_route_scope.csv`` alone. A missing table is an error, so the gate
    never switches off silently.
    """
    path = processed / LINKS_CSV
    if not path.is_file():
        raise FileNotFoundError(
            f"{path} is missing; run scripts/fr_aom_outturn.py to write {LINKS_CSV}"
        )
    links = pd.read_csv(path, dtype=str, keep_default_na=False)
    if not set(LINK_REQUIRED_FIELDS) <= set(links):
        raise ValueError(f"{path.name} lacks required link fields {LINK_REQUIRED_FIELDS}")
    if not links["status"].isin(LINK_STATUSES).all():
        raise ValueError(f"{path.name} has a status outside {sorted(LINK_STATUSES)}")
    linked = set(
        links.loc[links["status"].eq("linked"), ["aom_id", "network"]].itertuples(index=False)
    )
    unlinked: dict[str, list[str]] = {}
    for aom, name in links[["aom_id", "network"]].drop_duplicates().itertuples(index=False):
        if (aom, name) not in linked:
            unlinked.setdefault(aom, []).append(name)
    return {aom: sorted(names) for aom, names in unlinked.items()}


def calibrate_outturn(
    supply: pd.DataFrame,
    outturn: pd.DataFrame,
    *,
    mode: str = "bus",
    unlinked_networks: Mapping[str, Sequence[str]] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Apply comparable AOM rates to scheduled shares only after the coverage check.

    Each AOM's newest row is retained, including rejected rows for provenance.
    Only regular-bus journeys paired with commercial bus-km can calibrate, and
    only when every network of the AOM is linked to a feed (``unlinked_networks``
    from :func:`read_network_links`); otherwise boardings would be moved onto the
    IRIS of the linked part alone. ``coverage_ratio`` is written either way.
    """
    columns = ["vehicle_km", "boardings"]
    official = outturn.set_index("aom_id")
    if not official.index.is_unique:
        raise ValueError("Outturn calibration requires one reporting row per AOM")
    for field in columns:
        values = pd.to_numeric(official[field], errors="coerce").astype(float)
        official[field] = values.where(np.isfinite(values) & values.ge(0))
    # A source row whose figures cannot be used (shared AOM, N.S., unprinted
    # value) stays as provenance with its reason and no values.
    if "outturn_reason" in official:
        official["outturn_reason"] = official["outturn_reason"].replace("", None)
        official.loc[official["outturn_reason"].notna(), columns] = np.nan
    timed = supply.dropna(subset=["aom_id"]).groupby("aom_id")["scheduled_km"].sum(min_count=1)
    report = official.join(timed, how="outer")
    withheld = (
        report["outturn_reason"].notna()
        if "outturn_reason" in report
        else pd.Series(False, index=report.index)
    )
    if "scope" in report:
        scope = report["scope"].where(report["scope"].notna() & report["scope"].ne(""))
        scope = scope.fillna(OUTTURN_SCOPE)
    else:
        scope = pd.Series(OUTTURN_SCOPE, index=report.index)
    compatible = scope.eq(OUTTURN_SCOPE)
    mixed = scope.isin(MIXED_OUTTURN_SCOPES)
    historical_bus = scope.eq(BUS_DEADHEAD_SCOPE)
    source_reason = report.get(
        "scope_reason", pd.Series(None, index=report.index, dtype=object)
    ).replace("", None)
    scope_reason = source_reason.fillna(MIXED_OUTTURN_REASON)
    if mode == "all":
        # The all-mode reason leads; the source's own per-network reason follows.
        network_reason = scope.map({
            NETWORK_DEADHEAD_SCOPE: (
                "Network mileage includes deadheading and needs a scope-matched commercial split."
            ),
            NETWORK_CONTEXT_SCOPE: (
                "Published network context needs reviewed matching routes and evidence that "
                "boardings and commercial vehicle-km cover the same fixed-route services."
            ),
        })
        scope_reason = pd.Series([
            (f"{lead} {own}" if isinstance(own, str) else lead) if isinstance(lead, str) else rest
            for lead, own, rest in zip(network_reason, source_reason, scope_reason, strict=True)
        ], index=report.index, dtype=object)
    km = report["vehicle_km"].where(report["vehicle_km"].gt(0) & compatible)
    # Bus-only outturn whose vehicle-km include deadhead (the official TCU
    # definition) calibrates boardings only, as England allocates BUS01 by
    # measured mileage shares. Its km serve the scope check alone: scheduled km
    # must equal commercial km = inclusive km x (1 - deadhead share) for a share in
    # the cited range. No other tolerance is applied, because none is cited.
    inclusive_km = report["vehicle_km"].where(
        report["vehicle_km"].gt(0) & historical_bus & (mode == "bus")
    )
    inclusive = inclusive_km.notna()
    low_share, high_share = parameters("france")["deadhead_share_range"].value
    commercial_ratio = report["scheduled_km"] / km
    inclusive_ratio = report["scheduled_km"] / inclusive_km
    report["coverage_ratio"] = commercial_ratio.where(~inclusive, inclusive_ratio)
    report["raw_implied_boardings"] = (report["scheduled_km"] * report["boardings"] / km).where(
        ~inclusive, report["boardings"]
    )
    report["boardings_per_vehicle_km"] = (report["boardings"] / km).where(
        ~inclusive, report["boardings"] / report["scheduled_km"]
    )
    report["rate_basis"] = np.where(
        inclusive, "boardings per scheduled vehicle-km",
        np.where(km.notna(), "boardings per commercial vehicle-km", None),
    )
    eligible = commercial_ratio.gt(0) | (
        inclusive & inclusive_ratio.between(1 - high_share, 1 - low_share)
    )
    untraced = (
        supply.groupby("aom_id")["untraced_run_share"].sum().reindex(report.index).fillna(0).gt(0)
        if "untraced_run_share" in supply
        else pd.Series(False, index=report.index)
    )
    eligible &= ~untraced
    missing_networks = pd.Series(
        [
            ", ".join(unlinked_networks.get(aom, ())) if unlinked_networks else ""
            for aom in report.index
        ],
        index=report.index,
        dtype=object,
    )
    partly_linked = missing_networks.ne("")
    eligible &= ~partly_linked
    factor = (km / report["scheduled_km"]).where(~inclusive, 1.0).where(
        eligible & report["boardings"].notna()
    )
    report["calibration_factor"] = factor
    report["calibration_reason"] = np.select(
        [
            withheld,
            mixed & report["vehicle_km"].notna(),
            historical_bus & report["vehicle_km"].notna() & ~inclusive,
            ~compatible & ~inclusive & report["vehicle_km"].notna(),
            km.isna() & ~inclusive,
            partly_linked,
            report["scheduled_km"].isna(),
            untraced,
            ~eligible,
            report["boardings"].isna(),
        ],
        [
            report.get("outturn_reason", pd.Series(None, index=report.index, dtype=object)),
            scope_reason,
            DEADHEAD_REASON,
            "Unrecognised outturn scope. Needs bus-only boardings and bus-km.",
            "No reviewed commercial bus-km outturn.",
            UNLINKED_NETWORKS_REASON + missing_networks + ".",
            "No observed scheduled bus-km.",
            "Some scheduled bus runs have no route geometry.",
            np.where(
                inclusive,
                f"Scheduled-to-outturn bus-km ratio is outside {1 - high_share:.1%}–"
                f"{1 - low_share:.1%}, the cited deadhead share range "
                f"({low_share:.1%}–{high_share:.1%}).",
                "No positive scheduled bus-km to scale to the commercial outturn.",
            ),
            "No reviewed annual bus boarding outturn.",
        ],
        default=None,
    )
    allocated = supply.copy()
    allocated["calibrated_km"] = allocated["scheduled_km"] * allocated["aom_id"].map(factor)
    allocated["baseline_boardings"] = allocated["calibrated_km"] * allocated["aom_id"].map(
        report["boardings_per_vehicle_km"],
    )
    return allocated, report.reset_index()


def outturn_provenance(validation: pd.DataFrame) -> dict[str, dict]:
    """Per-AOM outturn source, year, scope, deadhead flag and calibration outcome."""

    def text(value: object) -> str | None:
        return value if isinstance(value, str) and value else None

    provenance = {}
    for record in validation.to_dict("records"):
        if pd.isna(record.get("year")):
            continue
        scope = text(record.get("scope")) or OUTTURN_SCOPE
        provenance[record["aom_id"]] = {
            "aom_id": record["aom_id"],
            "year": int(record["year"]),
            "source_file": text(record.get("source_file")),
            "page": text(record.get("page")),
            "method": text(record.get("method")),
            "scope": scope,
            "includes_deadhead": DEADHEAD_BY_SCOPE.get(scope),
            "rate_basis": text(record.get("rate_basis")),
            "url": text(record.get("source_url")),
            "calibration_reason": text(record.get("calibration_reason")),
        }
    return provenance


def outturn_reason(outturn: list[dict], iris_without_outturn: int, *, mode: str = "bus") -> str:
    """Name each contributing AOM whose reported outturn could not calibrate demand."""
    reasons = list(dict.fromkeys(
        f"AOM {item['aom_id']} ({item.get('year')}, {item.get('scope')}): "
        f"{item['calibration_reason']}"
        for item in outturn
        if item.get("calibration_reason")
    ))
    if mode == "all":
        reasons.insert(0, ALL_DEMAND_REASON)
    elif iris_without_outturn or not reasons:
        reasons.append(OUTTURN_REASON)
    return " ".join(reasons)


def unstored_sources(*names: str) -> list[dict]:
    """Cited France parameters whose source file is not stored under data/raw."""
    profile = parameters("france")
    return [
        {
            "parameter": name,
            "status": SOURCE_NOT_STORED,
            "url": profile[name].url,
            "table_page": profile[name].table_page,
            "download_status": profile[name].download_status,
        }
        for name in names
        if "local_file" in profile[name].model_fields_set and profile[name].local_file is None
    ]


def source_receipts(directory: Path) -> dict[str, dict]:
    receipt = directory / "SOURCES.txt"
    if not receipt.is_file():
        return {}
    rows = {}
    for line in receipt.read_text().splitlines():
        parts = line.split(maxsplit=4)
        if len(parts) == 5 and len(parts[1]) == 64 and parts[2].isdigit():
            date, sha256, size, filename, url = parts
            rows[filename] = {
                "source_date": date,
                "sha256": sha256,
                "size": int(size),
                "source_url": url,
            }
    return rows


def verify_source(directory: Path, name: str, receipt: dict) -> None:
    # The name must stay inside ``directory`` (relative, no ".."). Its target may be a staged
    # link (Kaggle mounts inputs read-only); the size and SHA-256 receipt binds the bytes.
    path = directory / name
    parts = Path(name).parts
    if not parts or Path(name).is_absolute() or ".." in parts or not receipt[
        "source_url"
    ].startswith("https://"):
        raise ValueError(f"Invalid source reference: {name}")
    if path.stat().st_size != receipt["size"] or _sha256(path) != receipt["sha256"]:
        raise ValueError(f"Source receipt mismatch: {name}")


def read_outturn(directory: Path, processed: Path) -> tuple[pd.DataFrame, pd.DataFrame]:
    outturn_path = processed / "aom_outturn.csv"
    route_path = processed / "bus_route_scope.csv"
    fields = ["aom", "year", "voyages", "veh_km", "source_file", "page"]
    route_fields = ["feed", "route_id", "aom_id", "scope", "scope_reason"]
    official = pd.DataFrame(columns=fields)
    if outturn_path.is_file():
        with outturn_path.open(newline="", encoding="utf-8-sig") as source:
            reader = csv.reader(source, strict=True)
            try:
                header = next(reader, [])
                if len(header) != len(set(header)) or not set(fields) <= set(header):
                    raise ValueError(f"{outturn_path.name} lacks unique required provenance fields")
                records = []
                for row in reader:
                    if not row:
                        continue
                    if len(row) != len(header):
                        raise ValueError(
                            f"{outturn_path.name}: malformed outturn CSV at line {reader.line_num}"
                        )
                    records.append(row)
            except csv.Error as exc:
                raise ValueError(
                    f"{outturn_path.name}: malformed outturn CSV at line {reader.line_num}"
                ) from exc
        official = pd.DataFrame(records, columns=header)
        if (
            "method" in official
            and not official["method"].str.contains(r"[^\W\d_]", regex=True).all()
        ):
            raise ValueError(f"{outturn_path.name}: malformed outturn CSV method field")
    receipts = source_receipts(directory)
    for name in official["source_file"].unique():
        if name not in receipts:
            raise ValueError(f"Missing source receipt: {name}")
        verify_source(directory, name, receipts[name])
    if not official["page"].str.strip().ne("").all():
        raise ValueError("An outturn row lacks its source locator")
    official = official.rename(
        columns={"aom": "aom_id", "voyages": "boardings", "veh_km": "vehicle_km"}
    )
    official["source_url"] = official["source_file"].map(
        {k: v["source_url"] for k, v in receipts.items()}
    )
    routes = (
        pd.read_csv(route_path, dtype=str, keep_default_na=False)
        if route_path.is_file()
        else pd.DataFrame(columns=route_fields)
    )
    if not set(route_fields) <= set(routes):
        raise ValueError(f"{route_path.name} lacks required route scope fields")
    scoped = routes["scope"].eq(OUTTURN_SCOPE)
    valid = (scoped & routes["aom_id"].str.fullmatch(r"\d{9}")) | (
        routes["scope"].eq("unscoped")
        & routes["aom_id"].eq("")
        & routes["scope_reason"].str.strip().ne("")
    )
    if not valid.all():
        raise ValueError(f"{route_path.name} has an invalid route scope")
    if not official.empty:
        official = official.assign(year=pd.to_numeric(official["year"], errors="raise").astype(int))
        if official.duplicated(["aom_id", "year"]).any():
            raise ValueError("Outturn must have one row per AOM and year")
        # Newest row per AOM, kept apart for TCU 2016 (the sensitivity) and the
        # other sources, so a newer AOM report never hides the TCU row.
        official = official.assign(_tcu=official["source_file"].eq(TCU_2016_SOURCE))
        official = (
            official.sort_values("year", kind="stable")
            .drop_duplicates(["aom_id", "_tcu"], keep="last")
            .drop(columns="_tcu")
        )
    if routes.duplicated(["feed", "route_id"]).any():
        raise ValueError("Each GTFS bus route can belong to only one reporting AOM")
    return official, routes


def read_utpf_source(raw: Path) -> tuple[pd.DataFrame, str]:
    """UTPF 2023 networks plus the PDF URL, after checking the derived CSV hash."""
    folder = raw / utpf.UTPF_SUBDIR
    receipt = json.loads((folder / "SOURCE.json").read_text())
    expected = receipt["derived"][utpf.NETWORKS_CSV]["sha256"]
    if _sha256(folder / utpf.NETWORKS_CSV) != expected:
        raise ValueError(f"{utpf.NETWORKS_CSV} does not match its SOURCE.json hash")
    return utpf.load_utpf(raw), receipt["url"]


BHNS_ROUTES_CSV = "bhns_routes.csv"
BHNS_ROUTE_FIELDS = ("agglomeration", "census_line", "feed", "route_id")


def read_bhns_routes(schemes: Path) -> pd.DataFrame:
    """Cerema BHNS census line-to-route crosswalk (``schemes/bhns_routes.csv``)."""
    path = schemes / BHNS_ROUTES_CSV
    routes = pd.read_csv(path, dtype=str, keep_default_na=False)
    if not set(BHNS_ROUTE_FIELDS) <= set(routes):
        raise ValueError(f"{BHNS_ROUTES_CSV} lacks fields {list(BHNS_ROUTE_FIELDS)}")
    return routes


def _place_key(name: str) -> str:
    """Accent-free words; UTPF's 'Rochelle (La)' and 's/' read as 'la rochelle', 'sur'."""
    name = re.sub(r"^(.*?)\s*\((\w+)\)$", r"\2 \1", name.strip())
    name = re.sub(r"\bs/", "sur ", name)
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return " ".join(re.findall(r"[a-z0-9]+", ascii_name.casefold()))


def _census_lines(networks: pd.DataFrame, bhns_routes: pd.DataFrame) -> dict[str, list[str]]:
    """Cerema census BHNS lines per UTPF network, matched by place name.

    A census agglomeration such as 'Antibes / Sophia Antipolis' matches a network
    whose name or AOM name contains any of its places as whole words.
    """
    places: dict[str, set[str]] = {}
    for agglomeration, line in zip(
        bhns_routes["agglomeration"], bhns_routes["census_line"], strict=True
    ):
        for place in re.split(r"\s+[/-]\s+", agglomeration):
            if key := _place_key(place):
                places.setdefault(key, set()).add(line)
    found = {}
    for name, aom_name in zip(
        networks["network"], networks.get("aom_name", pd.Series("", index=networks.index)),
        strict=True,
    ):
        aom_key = _place_key(aom_name) if isinstance(aom_name, str) else ""
        text = f" {_place_key(name)} | {aom_key} "
        lines = sorted(
            {line for key, group in places.items() if f" {key} " in text for line in group}
        )
        if lines:
            found[name] = lines
    return found


def _utpf_rows(
    networks: pd.DataFrame, source_url: str, census: dict[str, list[str]],
) -> pd.DataFrame:
    """One outturn row per AOM SIREN; withheld values carry ``outturn_reason``."""
    rows = []
    for aom_id, group in networks.groupby("aom_siren", sort=True):
        first = group.iloc[0]
        page = f"pp. {first['page']}"
        reason, scope, scope_reason = None, BUS_DEADHEAD_SCOPE, None
        census_lines = census.get(first["network"], [])
        if len(group) > 1:
            names = "; ".join(group["network"])
            reason = (
                f"UTPF 2023 prints several networks for this AOM ({names}). Network totals are "
                "not summed or split without a reviewed route scope for each."
            )
        elif bool(first["not_in_panel"]):
            reason = (
                f"UTPF 2023 marks network {first['network']} N.S. (not retained for ratios, "
                f"data may be biased), {page}."
            )
        elif pd.isna(first["trips_k"]) or pd.isna(first["km_produced_k"]):
            reason = f"UTPF 2023 network {first['network']}: {first['value_reason']}"
        elif not bool(first["bus_only"]):
            scope = NETWORK_DEADHEAD_SCOPE
            scope_reason = (
                f"UTPF 2023 prints the TCSP icon for network {first['network']} (the icon, not "
                "a mode census), so network totals may include non-bus or BHNS modes. The "
                "publication gives no bus split, so boardings are not apportioned. "
                "Needs a cited bus split (operator report or CRC)."
            )
        elif census_lines:
            # Bus-only needs both: no UTPF TCSP icon and no Cerema census BHNS line.
            scope = NETWORK_DEADHEAD_SCOPE
            scope_reason = (
                f"UTPF 2023 prints no TCSP icon for network {first['network']}, but the "
                f"Cerema BHNS census lists {'; '.join(census_lines)} there ({BHNS_ROUTES_CSV}). "
                "Network totals mix standard bus and BHNS, so boardings are not apportioned. "
                "Needs a cited standard-bus split (operator report or CRC)."
            )
        rows.append({
            "aom_id": aom_id,
            "year": UTPF_YEAR,
            "boardings": None if reason else float(first["trips_k"]) * 1000,
            "vehicle_km": None if reason else float(first["km_produced_k"]) * 1000,
            "source_file": UTPF_SOURCE_FILE,
            "page": page,
            "scope": scope,
            "scope_reason": scope_reason,
            "outturn_reason": reason,
            "method": f"UTPF Chiffres clés 2023, network {'; '.join(group['network'])}",
            "source_url": source_url,
        })
    return pd.DataFrame(rows)


def central_outturn(
    networks: pd.DataFrame, local: pd.DataFrame, source_url: str, *, bhns_routes: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame, list[dict]]:
    """Central outturn per AOM (UTPF 2023), the TCU 2016 sensitivity rows, and unmatched networks.

    Per AOM: a usable bus-only UTPF row first (no TCSP icon and no Cerema census
    BHNS line); else a cited bus split from an AOM report; else the UTPF row with
    its reason; else the AOM report row. TCU 2016 never enters central demand.
    """
    is_tcu = local["source_file"].eq(TCU_2016_SOURCE)
    tcu = local.loc[is_tcu]
    reports = local.loc[~is_tcu]
    # An AOM with a report row but no TCU row: the code does not check the AOM
    # against the TCU 2016 list, so "not reported" is not claimed either.
    report_only = reports.loc[~reports["aom_id"].isin(tcu["aom_id"]), ["aom_id"]]
    if not report_only.empty:
        tcu = pd.concat([tcu, report_only.drop_duplicates().assign(
            source_file=TCU_2016_SOURCE,
            scope=BUS_DEADHEAD_SCOPE,
            outturn_reason=(
                "No Cerema TCU 2016 row loaded for this AOM; its loaded outturn is an AOM "
                "report. Whether the AOM is in TCU 2016 is not checked. Needs the TCU 2016 "
                "row exported beside the report, or a check against the TCU 2016 list."
            ),
        )], ignore_index=True)
    matched = networks.loc[networks["aom_siren"].notna()]
    unmatched = [
        {"network": row["network"], "aom_reason": row["aom_reason"], "page": f"pp. {row['page']}"}
        for _, row in networks.loc[networks["aom_siren"].isna()].iterrows()
    ]
    census = _census_lines(matched, bhns_routes)
    survey = _utpf_rows(matched, source_url, census) if len(matched) else pd.DataFrame()
    if survey.empty:
        survey = pd.DataFrame(columns=["aom_id", "scope", "outturn_reason"])
    usable = survey["scope"].eq(BUS_DEADHEAD_SCOPE) & survey["outturn_reason"].isna()
    # As in calibrate_outturn, a report row without a scope is commercial bus.
    report_scope = reports.get("scope", pd.Series(None, index=reports.index, dtype=object))
    split = report_scope.replace("", None).fillna(OUTTURN_SCOPE).eq(OUTTURN_SCOPE)
    ranked = pd.concat([
        survey.loc[usable].assign(_rank=0),
        reports.loc[split].assign(_rank=1),
        survey.loc[~usable].assign(_rank=2),
        reports.loc[~split].assign(_rank=3),
    ], ignore_index=True)
    central = (
        ranked.sort_values(["aom_id", "_rank"], kind="stable")
        .drop_duplicates("aom_id")
        .drop(columns="_rank")
        .reset_index(drop=True)
    )
    return central, tcu.reset_index(drop=True), unmatched


def add_tcu_2016_sensitivity(
    report: pd.DataFrame,
    supply: pd.DataFrame,
    tcu: pd.DataFrame,
    *,
    mode: str = "bus",
    unlinked_networks: Mapping[str, Sequence[str]] | None = None,
) -> pd.DataFrame:
    """Add ``tcu_2016_*`` columns: the same calibration run on Cerema TCU 2016 alone."""
    _, sensitivity = calibrate_outturn(
        supply, tcu, mode=mode, unlinked_networks=unlinked_networks
    )
    columns = ["year", "boardings", "vehicle_km", "scope", "raw_implied_boardings",
               "calibration_factor", "calibration_reason"]
    sensitivity = sensitivity.reindex(columns=["aom_id", *columns]).rename(
        columns={c: f"tcu_2016_{c}" for c in columns}
    )
    absent = ~sensitivity["aom_id"].isin(tcu["aom_id"])
    sensitivity.loc[absent, "tcu_2016_calibration_reason"] = "AOM not reported in Cerema TCU 2016."
    out = report.merge(sensitivity, on="aom_id", how="left", validate="one_to_one")
    out["tcu_2016_calibration_reason"] = out["tcu_2016_calibration_reason"].where(
        out["tcu_2016_calibration_reason"].notna() | out["tcu_2016_calibration_factor"].notna(),
        "AOM not reported in Cerema TCU 2016.",
    )
    # An AOM in TCU 2016 with no central row (no matched UTPF network, no AOM
    # report, no scheduled km) keeps its row: sensitivity values, null central fields.
    tcu_only = sensitivity.loc[
        sensitivity["aom_id"].isin(tcu["aom_id"]) & ~sensitivity["aom_id"].isin(report["aom_id"])
    ]
    if tcu_only.empty:
        return out
    extra = tcu_only.reindex(columns=out.columns)
    extra["calibration_reason"] = TCU_ONLY_REASON
    if "outturn_reason" in extra:
        extra["outturn_reason"] = TCU_ONLY_REASON
    return pd.concat([out, extra], ignore_index=True)


def _complete_sum(values: pd.Series) -> float | None:
    return float(values.sum()) if len(values) and values.notna().all() else None


BHNS_CENSUS_GAPS = (
    "The Cerema BHNS census is built from AOM and operator declarations and may omit "
    "lines that were not declared as BHNS "
    "(https://www.cerema.fr/fr/actualites/panorama-detaille-bus-haut-niveau-service-bhns-france), "
    "so absence from it does not make a line a standard bus."
)


def _cost_mode(route_type: int) -> str:
    if route_type in route_types_for("bus"):
        return "unclassified bus"
    if route_type in {0, 900, 901, 902, 903, 906}:
        return "tram"
    if route_type in {1, 401, 402}:
        return "metro"
    return f"GTFS route type {route_type}"


def _classify_cost_routes(routes: pd.DataFrame, feed: str) -> pd.DataFrame:
    """Use producer route descriptions and reviewed feed/agency line lists."""
    route_types = pd.to_numeric(routes["route_type"], errors="coerce")
    modes = route_types.map(_cost_mode)
    network = parameters("france")["opex_network_classification"].value.get(feed, {})
    description = routes.get("route_desc", pd.Series("", index=routes.index))
    descriptions = description.str.strip().str.casefold()
    agencies = routes.get("agency_id", pd.Series("", index=routes.index)).fillna("")
    named_agency = agencies.ne("") & agencies.eq(network.get("agency_id"))
    short_names = routes.get("route_short_name", pd.Series("", index=routes.index))
    bus = modes.eq("unclassified bus")
    census = parameters("france")["bhns_census"].value["routes"].get(feed, [])
    standard = descriptions.isin({"bus standard", "autobus standard"}) | (
        named_agency & short_names.isin(network.get("standard_bus_short_names", []))
    )
    bhns = descriptions.isin({"bhns", "bus à haut niveau de service", "busway"}) | (
        named_agency & routes["route_id"].isin(network.get("bhns_route_ids", []))
    ) | routes["route_id"].isin(census)
    # The Cerema census is self-declared and may omit lines (BHNS_CENSUS_GAPS), so
    # a bus route outside it without standard-bus evidence stays unclassified.
    modes = modes.mask(bus & standard, "bus").mask(bus & bhns, "bhns")
    uses_tcsp = modes.isin({"bhns", "tram", "metro"})
    # A network runs TCSP when any route of the same operator in the feed does.
    # No such route does not prove the opposite, so that network stays unknown.
    operator = agencies.where(agencies.ne(""), "")
    with_tcsp = uses_tcsp.groupby(operator).transform("any")
    network_type = pd.Series(np.where(with_tcsp, "with_tcsp", "unknown"), index=routes.index)
    network_type = network_type.mask(named_agency, network.get("network_type", "unknown"))
    network_type = network_type.mask(uses_tcsp, "with_tcsp")
    return pd.DataFrame({
        "cost_mode": modes.to_numpy(), "network_type": network_type.to_numpy(),
    }, index=routes["route_id"])


def _local_rate_trail(mode: str) -> str | None:
    """Rail and coach have local observations only, which price no wider scope."""
    route_type = mode.removeprefix("GTFS route type ")
    if not route_type.isdigit():
        return None
    code = int(route_type)
    if code == 2 or 100 <= code < 200:
        key, service, unit = "opex_rate_route_type_2", "rail", "train-km"
    elif 200 <= code < 300:
        key, service, unit = "opex_rate_route_type_200", "coach", "coach-km"
    else:
        return None
    scopes = "; ".join(row["scope"] for row in parameters("france")[key].value["local"])
    return (
        f"No applicable operating-cost rate for {mode}: no national {service} value per {unit}. "
        f"Published values are local ({scopes}) and no screened route is matched to them."
    )


def bus_factor_sensitivity(bus_km: float | None, reason: str) -> dict:
    """Gross added-bus tonnes at the lowest and highest agglomeration-size factors."""
    source = parameters("france")["bus_vehicle_km_factor_sensitivity"]
    factors = source.value.values()
    tonnes = {
        "gross_bus_tonnes_low": None if bus_km is None else bus_km * min(factors) / 1000,
        "gross_bus_tonnes_high": None if bus_km is None else bus_km * max(factors) / 1000,
    }
    return {
        "kg_co2e_per_vehicle_km": source.value,
        **tonnes,
        "source": source.model_dump(exclude={"value"}),
        "unavailable": dict.fromkeys(
            (field for field, value in tonnes.items() if value is None), reason,
        ),
    }


def j2_money_evidence(mode: str, region: str) -> dict:
    """Cited per-bus capital, residual rule and fare benchmark. None of them is a scheme total."""
    profile = parameters("france")
    capex_source, fare_source = profile["j2_bus_capex"], profile["j2_fare_revenue_per_trip"]
    residual = profile["j2_residual_value"]
    unavailable = {}
    capex = rule = fare = None
    if mode == "bus":
        lives = {
            **profile["j2_bus_life_years"].value,
            "electric": profile["period_by_asset"].value["electric_new"],
        }
        priced = {
            motorisation: {
                "motorisation": motorisation,
                "eur_per_bus": rebase_euros(price, capex_source.price_base),
                "published_eur_per_bus": price,
                "asset_life_years": lives[motorisation],
            }
            for motorisation, price in capex_source.value.items()
        }
        capex = {
            "central": priced.pop("electric"),
            "sensitivity": priced,
            "price_year": price_year(),
            "published_price_base": capex_source.price_base,
            "source": capex_source.model_dump(exclude={"value"}),
        }
        rule = {
            "financial_residual_value_eur": residual.value["financial_eur"],
            "socio_economic_method": residual.value["socio_economic"],
            "source": residual.model_dump(exclude={"value"}),
        }
    else:
        unavailable["capex_benchmark"] = unavailable["residual_value_rule"] = (
            "The cited purchase prices and residual rule cover standard buses only."
        )
    if mode == "bus" and region != "ile-de-france":
        fare = {
            "eur_per_trip": rebase_euros(fare_source.value, fare_source.price_base),
            "price_year": price_year(),
            "source": fare_source.model_dump(exclude={"value"}),
        }
    else:
        unavailable["fare_benchmark"] = (
            "The fare benchmark covers provincial networks, not Île-de-France."
            if mode == "bus" else "The fare benchmark is applied to the bus screen only."
        )
    return {
        "capex_benchmark": capex, "residual_value_rule": rule, "fare_benchmark": fare,
        "unavailable": unavailable,
    }


def operating_cost_band(
    km: float | None, year: int, mode: str = "bus", *, network_type: str = "without_tcsp",
) -> dict:
    """Price the vehicle-km bounds at DGITM's constant real cost and at observed growth."""
    profile = parameters("france")
    bounds = profile["opex_mode_bounds"]
    growth = profile["opex_tcsp_growth" if network_type == "with_tcsp" else "opex_growth"]
    observed = profile["opex_growth_high_sensitivity"]
    if mode == "unclassified bus":
        reason = (
            f"Needs an official line classification as standard bus or BHNS. {BHNS_CENSUS_GAPS}"
        )
    elif mode == "unclassified service":
        reason = "Needs an official operating mode for this service."
    elif local := _local_rate_trail(mode):
        reason = local
    else:
        reason = f"No applicable Cerema operating-cost rate for {mode}."

    def band(trend: float | None, missing: str) -> dict:
        rates = [None, None]
        if mode in bounds.value and trend is not None:
            rates = [
                rebase_euros(rate * (1 + trend) ** (year - bounds.price_base), bounds.price_base)
                for rate in bounds.value[mode]
            ]
            missing = "Needs traced commercial vehicle-km."
        low, high = rates
        fields = {
            "unit_rate_low_eur_per_vehicle_km": low, "unit_rate_high_eur_per_vehicle_km": high,
            "opex_low_eur": None if km is None or low is None else km * low,
            "opex_high_eur": None if km is None or high is None else km * high,
        }
        return {**fields, "price_year": price_year(), "unavailable": dict.fromkeys(
            (field for field, value in fields.items() if value is None), missing,
        )}

    high_growth = observed.value.get(network_type)
    alternative = band(high_growth, reason if mode not in bounds.value else
                       "Needs evidence of whether the operating network has TCSP.")
    return {
        **band(growth.value, reason),
        "price_year": price_year(),
        "cerema_growth_sensitivity": alternative,
        "cost_sources": [item.model_dump(exclude={"value"}) for item in (bounds, growth, observed)],
    }


_COST_TOTAL_FIELDS = ("opex_low_eur", "opex_high_eur")
_COST_RATE_FIELDS = ("unit_rate_low_eur_per_vehicle_km", "unit_rate_high_eur_per_vehicle_km")
_COST_GROUPS = ["cost_mode", "network_type"]


def _sum_known(values: pd.Series) -> float | None:
    total = values.sum(min_count=1)
    return None if pd.isna(total) else float(total)


def _sum_growth_costs(bands: list[dict], coverage_reason: str | None) -> dict:
    costs = {}
    unavailable = {}
    for field in _COST_TOTAL_FIELDS:
        reason = coverage_reason or next(
            (band["unavailable"][field] for band in bands if band[field] is None), None,
        )
        if not bands and reason is None:
            reason = "Needs traced commercial vehicle-km by operating network."
        costs[field] = None if reason else sum(band[field] for band in bands)
        if reason:
            unavailable[field] = reason
    return {**costs, "price_year": price_year(), "unavailable": unavailable}


def _modal_cost_band(
    contributions: pd.DataFrame, year: int, *, coverage_reason: str | None = None,
) -> dict:
    bands: dict[str, dict] = {}
    rates: dict[tuple[str, str], dict] = {}
    unpriced: set[str] = set()
    sources: list[dict] = []
    for mode, parts in contributions.groupby("cost_mode", dropna=False):
        costs = []
        alternatives = []
        reasons = []
        mode_sources: list[dict] = []
        distance_reason = coverage_reason
        if parts["missing_length"].any() or parts["vehicle_km"].isna().any():
            distance_reason = "Some commercial vehicle-km for this mode are untraced."
            if coverage_reason:
                distance_reason = f"{coverage_reason} {distance_reason}"
        for network_type, group in parts.groupby("network_type", dropna=False):
            band = operating_cost_band(_sum_known(group["vehicle_km"]), year, mode,
                                       network_type=network_type)
            rates[mode, network_type] = band
            costs.append({field: band[field] for field in _COST_TOTAL_FIELDS})
            alternatives.append(band["cerema_growth_sensitivity"])
            for source in band["cost_sources"]:
                if source not in mode_sources:
                    mode_sources.append(source)
            if band[_COST_RATE_FIELDS[0]] is None:
                unpriced.add(band["unavailable"][_COST_RATE_FIELDS[0]])
            reasons.extend(band["unavailable"].values())
        mileage = _sum_known(parts["vehicle_km"])
        covered_costs = {
            field: _sum_known(values) for field, values in pd.DataFrame(costs).items()
        }
        if distance_reason:
            reasons.append(distance_reason)
        cost_reason = " ".join(dict.fromkeys(reasons))
        component = {
            "vehicle_km": None if distance_reason else mileage,
            **{field: None if cost_reason else cost for field, cost in covered_costs.items()},
            "cost_sources": mode_sources,
        }
        component["cerema_growth_sensitivity"] = _sum_growth_costs(alternatives, distance_reason)
        component["unavailable"] = {
            field: distance_reason if field == "vehicle_km" else cost_reason
            for field, value in component.items() if value is None
        }
        if distance_reason and mileage is not None:
            component["partial_vehicle_km"] = mileage
            component.setdefault("partial", {})["partial_vehicle_km"] = distance_reason
        if cost_reason:
            for field, cost in covered_costs.items():
                if cost is not None:
                    component[f"partial_{field}"] = cost
                    component.setdefault("partial", {})[f"partial_{field}"] = cost_reason
        bands[mode] = component
        sources.extend(source for source in mode_sources if source not in sources)

    complete = bool(bands) and all(
        band["opex_low_eur"] is not None for band in bands.values()
    )
    single = next(iter(rates.values())) if len(rates) == 1 else {}
    covered = {
        field: _sum_known(pd.Series([
            band.get(f"partial_{field}", band[field]) for band in bands.values()
        ], dtype=float))
        for field in _COST_TOTAL_FIELDS
    }
    classification = parameters("france")["opex_network_classification"]
    if bands:
        sources.append(classification.model_dump())
    return {
        "costs_by_mode": bands,
        "cerema_growth_sensitivity": _sum_growth_costs(
            [b["cerema_growth_sensitivity"] for b in bands.values()], coverage_reason,
        ),
        "unpriced_rate_reasons": sorted(unpriced),
        **{field: single.get(field) for field in _COST_RATE_FIELDS},
        "cost_sources": sources,
        **{field: cost if complete else None for field, cost in covered.items()},
        **{f"covered_{field}": cost for field, cost in covered.items()},
    }


def _empty_modal_mileage() -> pd.DataFrame:
    return pd.DataFrame(columns=["iris_code", *_COST_GROUPS, "vehicle_km", "missing_length"])


def a7_cost_screen(
    runs: int | None, route_km: float | None, year: int, *,
    departure_gap: float | None = None, mode: str = "bus",
) -> dict:
    km = None if runs is None or route_km is None else runs * route_km
    cost = (
        operating_cost_band(km, year)
        if mode == "bus"
        else _modal_cost_band(_empty_modal_mileage(), year)
    )
    zero_service = runs == 0 and km == 0
    if zero_service:
        # A complete zero gap needs no service, so its cost is zero at any rate.
        for band in (cost, cost["cerema_growth_sensitivity"]):
            for field in _COST_TOTAL_FIELDS:
                band[field] = 0.0
                band.get("unavailable", {}).pop(field, None)
        cost.update(covered_opex_low_eur=0.0, covered_opex_high_eur=0.0)
    elif mode == "all" and km == 0:
        cost.update(opex_low_eur=0.0, opex_high_eur=0.0)
    profile = parameters("france")
    benchmarks = []
    for key in ("opex_tcu_2019", "opex_tcu_2022"):
        source = profile[key]
        benchmarks.append({
            "eur_per_vehicle_km_by_tier": {
                tier: rebase_euros(rate, source.price_base) for tier, rate in source.value.items()
            },
            "price_year": price_year(),
            "source": source.model_dump(exclude={"value"}),
        })
    return {
        "weekday_departure_gap": departure_gap,
        "additional_vehicle_runs": runs,
        "route_km": route_km,
        "additional_vehicle_km": km,
        "covered_weekday_departure_gap": departure_gap if zero_service else None,
        "covered_additional_vehicle_runs": runs if zero_service else None,
        "covered_additional_vehicle_km": km if zero_service else None,
        "covered_opex_low_eur": None,
        "covered_opex_high_eur": None,
        "complete_cost_scope": cost["opex_low_eur"] is not None,
        "unit": "EUR per reference weekday",
        "tcu_cost_benchmarks": benchmarks,
        **cost,
    }


def procurement_screen(lots: int | None, *, mode: str = "bus") -> dict:
    evidence = parameters("france")["procurement_compensation"]
    low, high = [None if lots is None else rate * lots for rate in evidence.value]
    return {
        "lots": lots,
        "procurement_low_eur": rebase_euros(low, evidence.price_base),
        "procurement_high_eur": rebase_euros(high, evidence.price_base),
        "published_procurement_low_eur": low,
        "published_procurement_high_eur": high,
        "published_price_base": evidence.price_base,
        "procurement_source": evidence.model_dump(),
        "evidence_label": "upper quote observed in Île-de-France",
        "evidence_caveat": (
            "The Senate report quotes first-procedure compensation for unsuccessful "
            "candidates in conventioned rail tenders: Pays de la Loire €200,000 and "
            "IDFM €250,000. The package excludes Île-de-France Mobilités. "
            "The rail quotes are context for the selected AOMs' tender package."
            if mode == "all" else
            "The Senate report quotes first-procedure compensation for unsuccessful "
            "candidates in conventioned rail tenders: Pays de la Loire €200,000 and "
            "IDFM €250,000. The bus package excludes Île-de-France Mobilités, so the "
            "Île-de-France rail quote is transferred to non-IDF AOMs, and rail "
            "compensation is transferred to bus tenders."
        ),
        "basis": (
            "One compensated bidder per lot, using Pays de la Loire and IDFM "
            "first-procedure rail tender evidence."
        ),
        "operating_cost_change_eur": None,
    }


def _unavailable_car_diversion() -> dict:
    fields = {
        "car_diversion_share": None,
        **dict.fromkeys(
            f"{metric}_{endpoint}{unit}"
            for endpoint in ("low", "high")
            for metric, unit in (
                ("car_trips_replaced", ""), ("avoided_car_km", ""),
                ("avoided_car_tonnes", ""), ("avoided_car_value", "_eur"),
            )
        ),
    }
    return {**fields, "unavailable": dict.fromkeys(fields, CAR_DIVERSION_REASON)}


def carbon_screen(
    mode: str, year: int, *, gross_tonnes: float | None = None, gross_reason: str | None = None,
) -> dict:
    """Indicative carbon context. Scoped car savings come from the reviewed appraisal."""
    profile = parameters("france")
    price = carbon_unit_price(year, profile)
    historic = carbon_unit_price(year, profile, historic=True)
    out = {
        **_unavailable_car_diversion(),
        "carbon_price": price,
        "diversion_valuation_year": year,
        "other_diversion_contexts": [
            profile[key].model_dump() for key in (
                "car_diversion", "diversion_free_fare_context", "diversion_slo_coach_context",
            )
        ],
        "quinet_2019_sensitivity": {
            "carbon_price": historic, "price_year": price_year(), "carbon_valuation_year": year,
            "source": profile["carbon_quinet_2019_sensitivity"].model_dump(exclude={"value"}),
            "unavailable": {},
        },
        "car_diversion_sources": [
            profile[key].model_dump()
            for key in (
                "car_travel_emp", "car_operating_factor", "carbon", "carbon_growth",
                "carbon_plateau",
            )
        ],
        "unstored_sources": unstored_sources("carbon", "carbon_growth"),
        "gross_bus_tonnes": gross_tonnes,
    }
    if price is None:
        out["unavailable"]["carbon_price"] = "The opening year precedes the Quinet 2025 trajectory."
    if gross_tonnes is None:
        out["unavailable"]["gross_bus_tonnes"] = (
            gross_reason or "Needs scoped added bus vehicle-km and a cited fleet emissions factor."
        )
    historic_sensitivity = out["quinet_2019_sensitivity"]
    for endpoint in ("low", "high"):
        for field in (f"net_tonnes_saved_{endpoint}", f"net_carbon_value_{endpoint}_eur"):
            out[field] = None
            out["unavailable"][field] = CAR_DIVERSION_REASON
        field = f"net_carbon_value_{endpoint}_eur"
        historic_sensitivity[field] = None
        historic_sensitivity["unavailable"][field] = CAR_DIVERSION_REASON
    if historic is None:
        historic_sensitivity["unavailable"]["carbon_price"] = (
            "The opening year precedes the Quinet 2019 trajectory."
        )
    return out


def ademe_carbon_evidence(raw: Path) -> dict | None:
    """Read the verified ADEME snapshot and retain the unit of each relevant factor."""
    snapshot = load_snapshot(raw.parent, "ademe") if raw.name == "france" else None
    if snapshot is None:
        return None
    path, source = snapshot
    factors = parse_ademe(path.read_bytes())
    car = factors["43791"]
    profile = parameters("france")
    if car["unit"] != "kgCO2e/km" or car["kg_co2e"] != profile["car_factor"].value:
        raise ValueError("ADEME average-car vehicle-km factor differs from france.yaml")
    return {
        "file": path.name,
        "sha256": source["sha256"],
        "url": source["url"],
        "factors": {key: factors[key] for key in ("43791", "43739", "27998", "27999", "28000")},
    }


def fleet_bus_factor() -> FranceBusEmissionFactor:
    """ADEME's diesel urban-bus factor per vehicle-km for the added fleet (DGITM IV.6 §2)."""
    cited = parameters("france")["bus_vehicle_km_factor"]
    return FranceBusEmissionFactor(
        kg_co2e_per_vehicle_km=cited.value, source_title=cited.source_title,
        url=cited.url, table_page=cited.table_page,
    )


def scheduled_frequency_penalty(headway_min: pd.Series) -> pd.Series:
    """IGEDD's illustrative scheduled frequency effect, in generalised minutes."""
    model = parameters("france")["scheduled_frequency_effect"].value
    short, long = model["high_frequency_max_min"], model["low_frequency_min_min"]
    high_ratio = parameters("france")["wait_weight"].value / 2
    low_ratio, allowance = (
        model["low_frequency_interval_share"],
        model["low_frequency_allowance_min"],
    )
    short_effect = short * high_ratio
    long_effect = allowance + long * low_ratio
    interpolated = short_effect + (headway_min - short) * (long_effect - short_effect) / (
        long - short
    )
    return interpolated.where(headway_min.gt(short), headway_min * high_ratio).where(
        headway_min.lt(long), allowance + headway_min * low_ratio
    )


def _schedule_time_hours(areas: pd.DataFrame, uplift: float) -> pd.Series:
    headway = areas["headway_min"]
    # A representative GTFS interval supports schedule-based valuation. A
    # separate cited assessment can support actual random-arrival waiting.
    observed = areas.get("gtfs_wait_intervals", pd.Series(0, index=areas.index)).gt(0)
    random_arrivals = areas.get(
        "random_arrivals_supported", pd.Series(False, index=areas.index)
    ).eq(True)
    after = headway / (1 + uplift)
    modeled = (scheduled_frequency_penalty(headway) - scheduled_frequency_penalty(after)) / 60
    half_headway = (headway - after) * parameters("france")["wait_weight"].value / 120
    return modeled.where(observed).mask(random_arrivals, half_headway)


def frequency_screen(
    scope: pd.DataFrame,
    benchmark: float | None,
    year: int,
    *,
    mode: str = "bus",
    modal_supply: pd.DataFrame | None = None,
    bus_factor: FranceBusEmissionFactor | None = None,
    avoided_car_km: float | None = None,
    avoided_car_evidence: Evidence | None = None,
) -> dict:
    """Opening-year ps1 screening components with separate availability."""
    slow = (
        scope.iloc[:0]
        if benchmark is None or benchmark <= 0
        else scope[scope["headway_min"].gt(benchmark)]
    )
    # Only the traced share enters the operating-cost screen. Report the
    # size of the full headway cohort so its coverage is visible.
    cohort = slow[slow["scheduled_km"].gt(0)]
    headway = float(cohort["headway_min"].median()) if len(cohort) else None
    uplift = headway / benchmark - 1 if headway is not None else None
    supply = _complete_sum(cohort["scheduled_km"])
    untraced = slow.get("untraced_run_share", pd.Series(0.0, index=slow.index)).gt(0).any()
    excluded = slow.get("excluded_schedule", pd.Series(False, index=slow.index)).eq(True).any()
    complete_supply = (
        headway is not None and len(cohort) == len(slow) and not (untraced or excluded)
    )
    boardings = _complete_sum(cohort["baseline_boardings"])
    km = supply * uplift if supply is not None else None
    profile = parameters("france")
    bus_km = km
    coverage_reason = (
        "Some schedules in the below-target cohort are excluded."
        if excluded else None
    )
    distance_reason = coverage_reason or (
        "Some below-target IRIS lack traced commercial vehicle-km."
        if headway is not None else "Needs observed headways and commercial vehicle-km."
    )
    classified_mileage = mode == "all" or modal_supply is not None
    complete_bus_supply = complete_supply
    if not classified_mileage:
        cost_band = operating_cost_band(km, year)
    else:
        mileage = _empty_modal_mileage()
        if modal_supply is not None and uplift is not None:
            mileage = modal_supply.loc[modal_supply["iris_code"].isin(slow["iris_code"])].copy()
            mileage["vehicle_km"] = mileage["scheduled_km"] * uplift
            mileage["missing_length"] = mileage["untraced_run_share"].gt(0)
        if len(cohort) != len(slow) and not slow["iris_code"].isin(mileage["iris_code"]).all():
            coverage_reason = distance_reason
        cost_band = _modal_cost_band(mileage, year, coverage_reason=coverage_reason)
        bus_modes = mileage["cost_mode"].isin({"bus", "bhns", "unclassified bus"})
        bus_mileage = mileage.loc[bus_modes]
        bus_km = _sum_known(bus_mileage["vehicle_km"])
        complete_bus_supply = (
            complete_supply and slow["iris_code"].isin(bus_mileage["iris_code"]).all()
            and not bus_mileage["missing_length"].any() and bus_mileage["vehicle_km"].notna().all()
        )
    gross = france_bus_emissions_tonnes(bus_km, bus_factor) if mode == "bus" else None
    partial_distance = {}
    if classified_mileage and not complete_supply:
        partial_distance = {
            field: amount for field, amount in {
                "partial_baseline_scheduled_km": supply,
                **({"partial_added_vehicle_km": km} if mode == "all" else {}),
                "partial_added_bus_km": bus_km,
            }.items() if amount is not None
        }
        supply = km = bus_km = None
    elif mode == "bus" and not complete_bus_supply:
        if bus_km is not None:
            partial_distance["partial_added_bus_km"] = bus_km
        bus_km = None
    wait_hours = (
        _schedule_time_hours(cohort, uplift) if uplift is not None else pd.Series(dtype=float)
    )
    covered_wait_hours = wait_hours
    if "covered_headway_min" in cohort and uplift is not None:
        covered_wait_hours = _schedule_time_hours(cohort.assign(
            headway_min=cohort["covered_headway_min"],
            gtfs_wait_intervals=cohort["covered_gtfs_wait_intervals"],
        ), uplift)
    avoided_car_km = avoided_car_km if avoided_car_evidence is not None else None
    net = (
        avoided_car_km * profile["car_operating_factor"].value / 1000 - gross
        if complete_bus_supply and gross is not None and avoided_car_km is not None
        else None
    )
    carbon_price = carbon_unit_price(year, profile)

    # Value the France and Île-de-France pieces with their distinct published VoT.
    appraisal_rows, covered_rows = [], []
    for idf, part in cohort.groupby(cohort["region"].eq("ile-de-france")):
        baseline = _complete_sum(part["baseline_boardings"])
        times = wait_hours.loc[part.index]
        part_km = _complete_sum(part["scheduled_km"]) if mode == "bus" else None
        # All parts use the same service multiplier and demand elasticity,
        # so baseline boarding weights also weight the rule-of-half benefits.
        time_and_demand = times.notna() & part["baseline_boardings"].notna()
        observed_boardings = part.loc[time_and_demand, "baseline_boardings"]
        hours = None
        if time_and_demand.all():
            hours = (
                float((times * observed_boardings).sum() / baseline)
                if baseline
                else float(times.mean())
            )
        scheme = Scheme(
            country="france",
            scenario="ps1",
            region="all",
            urban_rural="all",
            opening_year=year,
            price_year=price_year(),
            years=1,
            ile_de_france=bool(idf),
            source_title="France NAP GTFS / AOM outturn",
            url=NAP_URL,
            table_page="Representative week and AOM coverage checks",
            annual=AnnualInputs(
                baseline_passengers=baseline,
                frequency_before=60 / headway,
                frequency_after=60 / benchmark,
                frequency_scales_service_km=True,
                time_saved_hours=hours,
                additional_vehicle_km=None if part_km is None else part_km * uplift,
            ),
        )
        appraisal_rows.append(appraise("france", "ps1", scheme))
        covered_boardings = part.get("covered_baseline_boardings", part["baseline_boardings"])
        selected_times = covered_wait_hours.loc[part.index]
        covered = selected_times.notna() & covered_boardings.notna()
        if covered.any():
            covered_boardings, selected_times = covered_boardings[covered], selected_times[covered]
            n = float(covered_boardings.sum())
            hours = (
                float((selected_times * covered_boardings).sum() / n)
                if n
                else float(selected_times.mean())
            )
            annual = scheme.annual.model_copy(
                update={"baseline_passengers": n, "time_saved_hours": hours}
            )
            covered_rows.append(
                appraise("france", "ps1", scheme.model_copy(update={"annual": annual}))
            )

    def appraisal_total(
        field: str, rows: list[dict] = appraisal_rows, *, sensitivity: str | None = None,
    ) -> float | None:
        if sensitivity:
            rows = [row.get("parameter_sensitivity", {}).get(sensitivity, {}) for row in rows]
        return _complete_sum(pd.Series([row.get(field) for row in rows], dtype=float))

    result = {
        "screened_iris": len(cohort),
        "below_target_iris": len(slow),
        "scoped_iris": len(scope),
        "headway_before_min": headway,
        "headway_after_min": benchmark if headway is not None else None,
        "baseline_scheduled_km": supply,
        "baseline_boardings": boardings,
        "added_bus_km": bus_km,
        **({"added_vehicle_km": km} if mode == "all" else {}),
        **partial_distance,
        "additional_trips": appraisal_total("additional_trips") if complete_supply else None,
        "annual_time_benefit_eur": appraisal_total("time_benefit") if complete_supply else None,
        "covered_annual_time_benefit_eur": appraisal_total("time_benefit", covered_rows),
        "covered_additional_trips": appraisal_total("additional_trips", covered_rows),
        "annual_operating_cost_eur": (
            None if classified_mileage else appraisal_total("operating_cost")
        ),
        **cost_band,
        "complete_cost_scope": bool(complete_supply and cost_band["opex_low_eur"] is not None),
        "schedule_wait_iris": int(wait_hours.notna().sum()),
        "generalised_time_change_min": float(wait_hours.mean() * 60)
        if wait_hours.notna().any()
        else None,
        "time_method": (
            profile["scheduled_frequency_effect"].model_dump()
            if "gtfs_wait_intervals" in cohort
            else None
        ),
        "igedd_time_sensitivity": {
            "annual_time_benefit_eur": appraisal_total("time_benefit", sensitivity="igedd_vot")
            if complete_supply else None,
            "price_year": price_year(),
            "source": profile["vot_igedd_sensitivity"].model_dump(exclude={"value"}),
        },
        "gross_bus_tonnes": gross if complete_bus_supply else None,
        "covered_gross_bus_tonnes": gross,
        "avoided_car_km": avoided_car_km,
        "net_tonnes_saved": net,
        "avoided_car_evidence": (
            avoided_car_evidence.model_dump() if avoided_car_km is not None else None
        ),
        "annual_carbon_benefit_eur": (
            net * carbon_price if net is not None and carbon_price is not None else None
        ),
        "unstored_sources": unstored_sources("carbon", "carbon_growth"),
        "aom_outturn": _scope_outturn(cohort),
        "iris_without_outturn": _iris_without_outturn(cohort),
    }
    if classified_mileage:
        cost_reason = " ".join(cost_band["unpriced_rate_reasons"]) or distance_reason
        if not complete_supply:
            result.update(dict.fromkeys(_COST_TOTAL_FIELDS))
            result["cerema_growth_sensitivity"] = _sum_growth_costs([], distance_reason)
        result["unavailable"] = {
            field: why for field, why in {
                "baseline_scheduled_km": distance_reason,
                "added_vehicle_km": distance_reason,
                "added_bus_km": (
                    distance_reason if not complete_bus_supply
                    else "No bus contribution is observed."
                ),
                **dict.fromkeys(_COST_TOTAL_FIELDS, cost_reason),
            }.items() if field in result and result[field] is None
        }
        result["partial"] = {
            **dict.fromkeys(partial_distance, distance_reason),
            **{
                f"covered_{field}": cost_reason for field in _COST_TOTAL_FIELDS
                if result[field] is None and result[f"covered_{field}"] is not None
            },
        }
    missing = result.setdefault("unavailable", {})
    if result["added_bus_km"] is None:
        missing.setdefault("added_bus_km", distance_reason)
    if partial_distance and not classified_mileage:
        result["partial"] = dict.fromkeys(partial_distance, distance_reason)
    if result["gross_bus_tonnes"] is None:
        missing["gross_bus_tonnes"] = (
            "Needs reviewed emissions covering the added service mix." if mode == "all"
            else distance_reason if not complete_bus_supply or bus_km is None
            else "Needs a cited emissions factor per vehicle-km for the added bus fleet."
        )
    if net is None:
        missing["net_tonnes_saved"] = missing.get(
            "gross_bus_tonnes", CAR_DIVERSION_REASON
        )
    if avoided_car_km is None:
        missing["avoided_car_km"] = missing["avoided_car_evidence"] = CAR_DIVERSION_REASON
    if result["annual_carbon_benefit_eur"] is None:
        missing["annual_carbon_benefit_eur"] = missing.get(
            "net_tonnes_saved", "The opening year precedes the Quinet 2025 trajectory."
        )
    if bus_factor is not None and mode == "bus":
        result["incremental_bus_factor"] = bus_factor.model_dump()
    for covered, full in (
        ("covered_annual_time_benefit_eur", "annual_time_benefit_eur"),
        ("covered_additional_trips", "additional_trips"),
    ):
        if result[covered] is not None and result[full] is None:
            result.setdefault("partial", {})[covered] = (
                "Covers only the IRIS and routes with matching boardings and timetable evidence."
            )
    if net is not None:
        carbon_scheme = scheme.model_copy(update={"annual": AnnualInputs(net_tonnes_saved=net)})
        result["annual_carbon_benefit_eur"] = appraise("france", "ps1", carbon_scheme)[
            "carbon_benefit"
        ]
    alternative = result["igedd_time_sensitivity"]
    if alternative["annual_time_benefit_eur"] is None:
        alternative["unavailable"] = {"annual_time_benefit_eur": REASONS["time_benefit"]}
    return result


def _iris_without_outturn(areas: pd.DataFrame) -> int:
    if "aom_outturn" not in areas:
        return len(areas)
    return int(
        sum(
            not isinstance(records, (list, tuple, np.ndarray)) or len(records) == 0
            for records in areas["aom_outturn"]
        )
    )


def _scope_outturn(areas: pd.DataFrame) -> list[dict]:
    sources = {}
    if "aom_outturn" in areas:
        for records in areas["aom_outturn"].dropna():
            sources.update((item["aom_id"], item) for item in records)
    return [sources[aom] for aom in sorted(sources)]


def _a7_gap(
    areas: pd.DataFrame, target: float | None, year: int, patterns: pd.DataFrame | None = None,
    *, mode: str = "bus",
) -> dict:
    if target is None or not np.isfinite(target) or target < 0:
        service = "bus" if mode == "bus" else "public transport"
        reason = f"Needs a national weekday {service} target from observed service and population."
        gap = a7_cost_screen(None, None, year, mode=mode)
        gap[A7_OBSERVED_GAP] = None
        gap.setdefault("unavailable", {}).update(dict.fromkeys(
            (field for field, value in gap.items() if value is None), reason,
        ))
        return gap
    if not {"trips_per_capita", "population"} <= set(areas):
        areas = areas.reindex(columns=areas.columns.union(["trips_per_capita", "population"]))
    population, service, scored = a7_service_inputs(areas)
    unknown = ~population.eq(0).fillna(False) & ~scored
    scope_gap = A7_UNKNOWN_SCOPE if unknown.any() else None
    deficit = (target - service[scored]).clip(lower=0) * population[scored]
    deficit = deficit[deficit.gt(0)]
    n_scored = int(scored.sum())
    departures = float(deficit.sum()) if n_scored else None
    zero_gap = departures == 0 and not scope_gap
    gap = a7_cost_screen(
        0 if zero_gap else None, 0.0 if zero_gap else None, year,
        departure_gap=departures if not scope_gap else None, mode=mode,
    )
    gap.update(n_scored=n_scored, n_unscored=len(areas) - n_scored)
    unavailable = gap.setdefault("unavailable", {})
    if scope_gap or not n_scored:
        reason = scope_gap or "No IRIS with observed weekday service and positive population."
        gap[A7_OBSERVED_GAP] = departures
        if departures is not None:
            gap["partial"] = {A7_OBSERVED_GAP: f"Scored cohort only. {reason}"}
        if departures == 0:
            covered = dict(
                covered_weekday_departure_gap=0.0, covered_additional_vehicle_runs=0,
                covered_additional_vehicle_km=0.0, covered_opex_low_eur=0.0,
                covered_opex_high_eur=0.0,
            )
            gap.update(covered)
            gap["partial"].update(dict.fromkeys(covered, reason))
        unavailable.update({field: reason for field, value in gap.items() if value is None})
    if deficit.empty:
        if reason := unavailable.get("opex_low_eur"):
            gap["cerema_growth_sensitivity"]["unavailable"].update(
                dict.fromkeys(_COST_TOTAL_FIELDS, reason),
            )
        return gap
    by_iris = pd.Series(deficit.to_numpy(), index=areas.loc[deficit.index, "iris_code"])
    if patterns is None or patterns.empty:
        unavailable.update({
            field: scope_gap or MISSING_BOARDING_PATTERN for field, value in gap.items()
            if value is None
        })
        return {
            **gap,
            "missing_route_length_iris_count": len(by_iris),
            "missing_route_length_iris": sorted(by_iris.index),
        }

    serving = patterns.loc[patterns["iris_code"].isin(by_iris.index)].copy()
    serving["scheduled_departures"] = serving["weekday_runs"] * serving["boardable_stops"]
    local_departures = serving.groupby("iris_code")["scheduled_departures"].transform("sum")
    departure_gaps = (
        serving["iris_code"].map(by_iris) * serving["scheduled_departures"] / local_departures
    )
    # Each additional run delivers a call at every boardable stop on the
    # pattern. The largest assigned requirement sets the pattern's uplift.
    serving["runs_needed"] = departure_gaps / serving["boardable_stops"]
    classified_patterns = mode == "all" or "cost_mode" in serving
    if classified_patterns:
        serving = serving.reindex(columns=serving.columns.union(_COST_GROUPS, sort=False))
        serving[_COST_GROUPS] = serving[_COST_GROUPS].fillna({
            "cost_mode": "unclassified bus" if mode == "bus" else "unclassified service",
            "network_type": "unknown",
        })
    groups = A7_PATTERN_KEYS + (_COST_GROUPS if classified_patterns else [])
    runs = serving.groupby(groups, as_index=False).agg(
        runs=("runs_needed", "max"), length_km=("length_km", "first")
    )
    runs["runs"] = np.ceil(runs["runs"])
    runs["vehicle_km"] = runs["runs"] * runs["length_km"]
    runs["missing_length"] = runs["length_km"].isna()
    traced = serving["length_km"].notna()
    no_pattern = by_iris.index.difference(serving["iris_code"])
    missing = sorted(no_pattern.union(serving.loc[~traced, "iris_code"]))
    total_km = _sum_known(runs["vehicle_km"])
    complete = not missing and not scope_gap and total_km is not None
    if classified_patterns:
        coverage_reason = scope_gap or (MISSING_BOARDING_PATTERN if len(no_pattern) else None)
        cost = _modal_cost_band(runs, year, coverage_reason=coverage_reason)
        bands = {
            key for key in runs[_COST_GROUPS].drop_duplicates().itertuples(index=False, name=None)
            if operating_cost_band(None, year, key[0], network_type=key[1])[_COST_RATE_FIELDS[0]]
            is not None
        }
        priced = traced & pd.MultiIndex.from_frame(serving[_COST_GROUPS]).isin(bands)
        priced_runs = runs.loc[~runs["missing_length"] & pd.MultiIndex.from_frame(
            runs[_COST_GROUPS]
        ).isin(bands)]
    else:
        priced = traced
        priced_runs = runs.loc[~runs["missing_length"]]
        covered_cost = operating_cost_band(total_km, year)
        cost = {f"covered_{field}": covered_cost[field] for field in _COST_TOTAL_FIELDS}
    if complete:
        total_runs = int(runs["runs"].sum())
        gap.update(a7_cost_screen(total_runs, total_km / total_runs, year,
                                  departure_gap=departures, mode=mode))
    gap.update(cost)
    complete_cost = complete and gap["opex_low_eur"] is not None
    reason = scope_gap or " ".join(cost.get("unpriced_rate_reasons", ())) or (
        "Needs boardable weekday patterns and traced commercial vehicle-km for the full gap."
    )
    priced_fields = {
        "covered_additional_vehicle_runs": (
            int(priced_runs["runs"].sum()) if not priced_runs.empty else None
        ),
        "covered_weekday_departure_gap": _sum_known(departure_gaps[priced]),
        "covered_additional_vehicle_km": _sum_known(priced_runs["vehicle_km"]),
    }
    gap.update(priced_fields, complete_cost_scope=complete_cost)
    gap["unavailable"] = {
        field: reason for field, value in gap.items() if value is None
    }
    if not complete_cost:
        covered_fields = (*priced_fields, *(f"covered_{field}" for field in _COST_TOTAL_FIELDS))
        gap.setdefault("partial", {}).update({
            field: reason for field in covered_fields if gap[field] is not None
        })
    return {
        **gap,
        "missing_route_length_iris_count": len(missing),
        "missing_route_length_iris": missing,
        "no_boarding_pattern_iris_count": len(no_pattern),
        "priced_iris_using_route_parquet": int(
            serving.loc[priced & serving["uses_route_parquet"].eq(True), "iris_code"].nunique()
        ),
        "priced_iris_using_stop_distances": int(
            serving.loc[priced & serving["uses_stop_distances"].eq(True), "iris_code"].nunique()
        ),
    }


def rank_annual_costs(rows: list[dict], year: int) -> list[dict]:
    """Rank common-year recurring costs by the ordering their bounds support."""
    eligible = [
        row
        for row in rows
        if row["comparable"]
        and row["opening_year"] == year
        and row["low"] is not None
        and row["high"] is not None
    ]
    if len(eligible) < 2:
        return []
    ranked = []
    for row in eligible:
        other = [candidate for candidate in eligible if candidate is not row]
        ranked.append(
            {
                "section_id": row["section_id"],
                "rank_low": 1 + sum(candidate["high"] < row["low"] for candidate in other),
                "rank_high": 1 + sum(candidate["low"] < row["high"] for candidate in other),
            }
        )
    return sorted(ranked, key=lambda row: (row["rank_low"], row["rank_high"], row["section_id"]))


def _ranked_cost_summary(
    rows: list[dict], year: int,
) -> tuple[list[dict], float | None, float | None]:
    ranking = rank_annual_costs(rows, year)
    ranked_ids = {row["section_id"] for row in ranking}
    ranked_costs = [row for row in rows if row["section_id"] in ranked_ids]
    return (
        ranking,
        min((row["low"] for row in ranked_costs), default=None),
        min((row["high"] for row in ranked_costs), default=None),
    )


def _refresh_comparison(screen: dict, overrides: dict[str, Scheme]) -> None:
    rows = screen["rows"]
    for index, row in enumerate(rows):
        scenario = row["section_id"]
        study = overrides.get(scenario)
        if study is not None:
            result = appraise("france", study.scenario, scheme_for_appraisal(study))
            cost = result["operating_cost"]
            reason = result["unavailable"].get("operating_cost")
            if scenario == "ps4":
                row = {
                    "section_id": scenario, "operating_cost_change_eur": cost,
                    "operating_cost_opening_year": study.opening_year,
                    "price_year": study.price_year,
                    "reason": reason, "appraisal_source": study.url,
                }
            else:
                costs = [
                    case["operating_cost"] for case in result["sensitivity"].values()
                    if case["operating_cost"] is not None
                ]
                row = {
                    "section_id": scenario, "low": min(costs, default=None),
                    "high": max(costs, default=None), "unit": "EUR/year",
                    "price_year": study.price_year, "opening_year": study.opening_year,
                    "comparable": bool(costs), "basis": "annual incremental operating cost",
                    "aom_outturn": [], "reason": None if costs else reason,
                    "appraisal_source": study.url,
                }
            rows[index] = row
        if all(row.get(field) is None for field in ("low", "high", "operating_cost_change_eur")):
            row["price_year"] = None
            row.setdefault("unavailable", {})["price_year"] = (
                row.get("unavailable", {}).get("procurement_low_eur")
                or "No operating cost with a documented price year is available for this scenario."
            )
    if overrides:
        annual_rows = [row for row in rows if row["section_id"] != "ps4"]
        ranking, low, high = _ranked_cost_summary(annual_rows, screen["opening_year"])
        reason = (
            "A ranking needs at least two comparable scoped annual costs." if not ranking
            else "Annual costs are reported as scenario-specific intervals." if low != high
            else None
        )
        screen.update(
            ranking=ranking, lowest_annual_cost_low_eur=low, lowest_annual_cost_high_eur=high,
            value=low if low == high else None, reason=reason,
        )
        for field in ("lowest_annual_cost_low_eur", "lowest_annual_cost_high_eur", "value"):
            if screen[field] is None:
                screen["unavailable"][field] = reason
            else:
                screen["unavailable"].pop(field, None)


def _frequency_effect_reasons(unavailable: dict) -> None:
    # Older Parquet screens reused the section's operating-cost reason for these effects.
    for field, effect in (
        ("additional_trips", "additional_trips"),
        ("covered_additional_trips", "additional_trips"),
        ("annual_time_benefit_eur", "time_benefit"),
        ("covered_annual_time_benefit_eur", "time_benefit"),
        ("net_tonnes_saved", "net_tonnes_saved"),
        ("annual_carbon_benefit_eur", "carbon_benefit"),
    ):
        if unavailable.get(field) in (PS1_COST_RANGE_REASON, PS1_COST_INPUTS_REASON):
            unavailable[field] = REASONS[effect]


_UNMATCHED_LOCAL = " and no screened route is matched to them."


def split_cited(reason: str) -> tuple[str, list[str]]:
    """Separate the sentences that name a missing input from those that cite inputs."""
    kept: list[str] = []
    cited: list[str] = []
    for sentence in re.split(r"(?<=\.) (?=[A-Z])", reason):
        if " are cited " in sentence or sentence.startswith("Searched the IGF"):
            cited.append(sentence)
        elif sentence.startswith("Published values are local ("):
            cited.append(sentence.removesuffix(_UNMATCHED_LOCAL).rstrip(".") + ".")
            kept.append("No screened route is matched to a local published value.")
        else:
            kept.append(sentence)
    if not kept:
        return reason, []
    return " ".join(dict.fromkeys(kept)), cited


def _move_cited(node: object, cited: dict[str, None]) -> object:
    """Copy of a stats payload whose reasons hold only absences; citations go to ``cited``."""
    def clean(text: object) -> object:
        if not isinstance(text, str):
            return text
        reason, found = split_cited(text)
        cited.update(dict.fromkeys(found))
        return reason

    if isinstance(node, list):
        return [_move_cited(item, cited) for item in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for key, value in node.items():
        if key in ("unavailable", "partial") and isinstance(value, dict):
            out[key] = {field: clean(text) for field, text in value.items()}
        else:
            out[key] = clean(value) if key == "reason" else _move_cited(value, cited)
    return out


def section_rows(
    areas: pd.DataFrame,
    year: int,
    studies: dict[SchemeKey, Scheme] | None = None,
    *,
    mode: str = "bus",
    ademe: dict | None = None,
    boarding_patterns: pd.DataFrame | None = None,
    modal_supply: pd.DataFrame | None = None,
) -> list[dict]:
    """Emit one row per section and filter for the selected service mode."""
    profile = parameters("france")
    tad = profile["tad_cost_benchmark"]
    cost_evidence = profile["scheme_cost_evidence"].value
    base = price_year()
    studies = {
        key: _common_price_scheme(study)
        for key, study in (studies or {}).items() if key[2] == mode
    }
    reviewed = {
        key: appraise("france", study.scenario, scheme_for_appraisal(study))
        for key, study in studies.items()
    }
    elderly = elderly_q3_threshold(areas)
    # IRIS populations vary widely, so the gap target weights IRIS by residents.
    target = population_weighted_median_tpc(areas)
    service = "bus" if mode == "bus" else "public transport"
    top_aoms: list[str] = []
    if target is not None and target > 0 and {"aom_id", "aom_name"} <= set(areas):
        top, _ = top_underserved_aoms(areas, areas, national_median_tpc=target)
        if top is not None and "aom_id" in top:
            top_aoms = top["aom_id"].astype(str).tolist()
    rows = []
    for area_type in ("all", "urban", "rural"):
        peers = areas if area_type == "all" else areas[areas["urban_rural"].eq(area_type)]
        median = peers["headway_min"].median()
        benchmark = None if pd.isna(median) else float(median)
        for region in ["all", *sorted(areas["region"].dropna().unique())]:
            region_areas = peers if region == "all" else peers[peers["region"].eq(region)]
            ps1, ps1_scope_reason = ps1_scope(region_areas)
            ps2, ps2_scope_reason = ps2_scope(region_areas)
            ps3, ps3_scope_reason = ps3_scope(region_areas, elderly)
            screen = frequency_screen(
                region_areas.iloc[:0] if ps1 is None else ps1,
                benchmark,
                year,
                mode=mode,
                modal_supply=modal_supply,
                bus_factor=fleet_bus_factor() if mode == "bus" else None,
            )
            carbon = carbon_screen(
                mode, year, gross_tonnes=screen["gross_bus_tonnes"],
                gross_reason=screen["unavailable"].get("gross_bus_tonnes"),
            )
            carbon["annual_carbon_benefit_eur"] = screen["annual_carbon_benefit_eur"]
            if carbon["annual_carbon_benefit_eur"] is None:
                carbon["unavailable"]["annual_carbon_benefit_eur"] = (
                    screen["unavailable"]["annual_carbon_benefit_eur"]
                )
            carbon["incremental_bus_vehicle_km"] = screen["added_bus_km"]
            if carbon["incremental_bus_vehicle_km"] is None:
                carbon["unavailable"]["incremental_bus_vehicle_km"] = (
                    screen["unavailable"]["added_bus_km"]
                )
            scope_outturn = _scope_outturn(region_areas)
            exhibit_outturn = {
                item["aom_id"]: item for item in scope_outturn if item.get("calibration_reason")
            }
            exhibit_outturn.update((item["aom_id"], item) for item in screen["aom_outturn"])
            exhibit_sources = [exhibit_outturn[aom] for aom in sorted(exhibit_outturn)]
            carbon["aom_outturn"] = exhibit_sources
            carbon["bus_factor_sensitivity"] = bus_factor_sensitivity(
                screen["added_bus_km"] if mode == "bus" else None,
                carbon["unavailable"].get(
                    "incremental_bus_vehicle_km",
                    "The agglomeration factors cover the bus fleet only.",
                ),
            )
            if ademe is not None:
                carbon["ademe_snapshot"] = ademe
            if (
                screen["covered_additional_trips"] is not None
                and screen["additional_trips"] is None
            ):
                carbon["covered_avoided_car"] = _unavailable_car_diversion()
            gap = _a7_gap(region_areas, target, year, boarding_patterns, mode=mode)
            gap["target_trips_per_capita"] = target
            gap["target_method"] = A7_TARGET_METHOD.format(service=service)
            gap["aom_outturn"] = scope_outturn
            package_aoms = top_aoms if (region, area_type) == ("all", "all") else []
            procurement = procurement_screen(len(package_aoms) or None, mode=mode)
            if not package_aoms:
                procurement_reason = (
                    "The national tender package requires identified AOMs and a lot count."
                )
            else:
                procurement_reason = (
                    "The published bidder-compensation quotes have unspecified price years."
                )
            procurement["aom_outturn"] = (
                _scope_outturn(areas[areas["aom_id"].astype(str).isin(package_aoms)])
                if package_aoms
                else []
            )
            demand_reason = outturn_reason(
                exhibit_sources if mode == "all" else screen["aom_outturn"],
                screen["iris_without_outturn"],
                mode=mode,
            )
            j1_reason = (
                demand_reason
                if screen["schedule_wait_iris"] and screen["baseline_boardings"] is None
                else "Needs boarding-eligible scheduled intervals (minutes) or a local waiting "
                f"study in the selected IRIS, plus annual {service} boardings for the opening year."
            )
            ps1_reason = (
                "Cerema publishes a range of EUR per vehicle-km by mode."
                if mode == "all" and screen["opex_low_eur"] is not None
                else PS1_COST_RANGE_REASON if screen["opex_low_eur"] is not None
                else f"Needs timed weekday headways and traced annual {service} vehicle-km "
                "in below-target F-EDI decile-1 IRIS."
                if mode == "all" else PS1_COST_INPUTS_REASON
            )
            if screen.get("unpriced_rate_reasons"):
                ps1_reason = " ".join(screen["unpriced_rate_reasons"])
            gap_cost_reason = gap.get("unavailable", {}).get("opex_low_eur") or (
                MISSING_BOARDING_PATTERN if mode == "all" else cost_evidence["a7"]
            )
            ps2_reason = (
                "The after-19:00 cohort needs annual incremental vehicle-km by service mode "
                "from an opening-year timetable serving the selected IRIS."
            )
            ps3_reason = (
                "Needs incremental TAD passenger trips/year and the contract operating cost "
                "in EUR per trip or EUR per year, with its price year, for the opening-year "
                "rural service."
            )
            ps4_reason = cost_evidence["ps4"]
            procurement["unavailable"] = {
                field: ps4_reason if field == "operating_cost_change_eur" else procurement_reason
                for field, amount in procurement.items()
                if amount is None
            }
            j3_reason = screen["unavailable"].get(
                "net_tonnes_saved", "Needs scoped net emissions and a central carbon valuation."
            )
            ps5_reason = "A ranking needs at least two comparable scoped annual costs."
            ps2_count = None if ps2 is None else len(ps2)
            ps3_count = None if ps3 is None else len(ps3)
            results = {
                "a7": (
                    gap["opex_low_eur"] if gap["opex_low_eur"] == gap["opex_high_eur"] else None,
                    gap["unit"],
                    gap_cost_reason if gap["opex_low_eur"] is None
                    else "Cerema publishes a range of costs per vehicle-km.",
                    gap,
                ),
                "j1": (
                    screen["annual_time_benefit_eur"],
                    "EUR/year",
                    j1_reason,
                    {
                        "aom_outturn": exhibit_sources,
                        "schedule_wait_iris": screen["schedule_wait_iris"],
                        "covered_annual_time_benefit_eur": screen[
                            "covered_annual_time_benefit_eur"
                        ],
                        "partial": {
                            field: reason for field, reason in screen.get("partial", {}).items()
                            if field == "covered_annual_time_benefit_eur"
                        },
                        "generalised_time_change_min": screen["generalised_time_change_min"],
                        "time_method": screen["time_method"],
                        "igedd_time_sensitivity": screen["igedd_time_sensitivity"],
                    },
                ),
                "j2": (
                    None,
                    "ratio",
                    cost_evidence["j2"] if mode == "bus" else
                    "Needs reviewed capital, residual value, operating costs, fares, taxes "
                    "and complete benefits for the selected service modes.",
                    {
                        "aom_outturn": screen["aom_outturn"],
                        "unstored_sources": unstored_sources("carbon", "carbon_growth"),
                        **j2_money_evidence(mode, region),
                    },
                ),
                "j3": (
                    screen["net_tonnes_saved"],
                    "tCO2e/year",
                    j3_reason,
                    carbon,
                ),
                "ps1": (screen["annual_operating_cost_eur"], "EUR/year", ps1_reason, screen),
                "ps2": (
                    None,
                    "EUR/year",
                    ps2_reason,
                    {
                        "scoped_iris": ps2_count,
                        "aom_outturn": _scope_outturn(ps2) if ps2 is not None else [],
                    },
                ),
                "ps3": (
                    None,
                    "EUR/year",
                    ps3_reason,
                    {
                        "scoped_iris": ps3_count,
                        "aom_outturn": _scope_outturn(ps3) if ps3 is not None else [],
                        "benchmark_low": rebase_euros(tad.value[0], tad.price_base),
                        "benchmark_high": rebase_euros(tad.value[1], tad.price_base),
                        "benchmark": {
                            "published_low": tad.value[0],
                            "published_high": tad.value[1],
                            "unit": tad.unit,
                            "source": tad.url,
                            "published_range": f"€{tad.value[0]}–{tad.value[1]} per TAD trip",
                            "published_price_base": tad.price_base,
                            "basis": "published TAD unit benchmark",
                        },
                        "unstored_sources": unstored_sources("tad_cost_benchmark"),
                    },
                ),
                "ps4": (
                    None,
                    "EUR one-off",
                    procurement_reason,
                    {**procurement, "aom_ids": package_aoms},
                ),
            }
            annual_costs = []
            for scenario in ("ps1", "ps2", "ps3"):
                study = studies.get((region, area_type, mode, scenario))
                value, unit, reason, stats = results[scenario]
                if study is None:
                    low, high = stats.get("opex_low_eur"), stats.get("opex_high_eur")
                    comparable = stats.get("complete_cost_scope", False)
                    opening_year = year
                else:
                    result = reviewed[(region, area_type, mode, scenario)]
                    value = result["operating_cost"]
                    costs = [case["operating_cost"] for case in result["sensitivity"].values()]
                    endpoints = [cost for cost in costs if cost is not None]
                    low, high = (min(endpoints), max(endpoints)) if endpoints else (None, None)
                    if low is not None:
                        reason = (
                            "The source reports an operating-cost range."
                            if value is None
                            else reason
                        )
                    else:
                        reason = result["unavailable"].get("operating_cost", reason)
                    comparable = low is not None
                    opening_year = study.opening_year
                    stats.update(opex_low_eur=low, opex_high_eur=high, appraisal_source=study.url)
                    if scenario == "ps1":
                        stats["complete_cost_scope"] = comparable
                    if scenario in {"ps2", "ps3"}:
                        stats["annual_additional_trips"] = result["additional_trips"]
                        annual = study.forecasts.get(study.opening_year, study.annual)
                        if annual is not None:
                            km = annual.additional_vehicle_km
                            if km is None and None not in (
                                annual.service_km_before,
                                annual.service_km_after,
                            ):
                                km = annual.service_km_after - annual.service_km_before
                            stats["added_vehicle_km"] = km
                    results[scenario] = value, unit, reason, stats
                annual_costs.append(
                    {
                        **({"cerema_growth_sensitivity": stats["cerema_growth_sensitivity"]}
                           if "cerema_growth_sensitivity" in stats and study is None else {}),
                        "section_id": scenario,
                        "low": low,
                        "high": high,
                        "unit": "EUR/year",
                        "price_year": base,
                        "opening_year": opening_year,
                        "comparable": comparable,
                        "basis": "annual incremental operating cost",
                        "aom_outturn": stats["aom_outturn"],
                        "reason": reason if low is None else None,
                    }
                )
            ranking, cheapest_low, cheapest_high = _ranked_cost_summary(annual_costs, year)
            results["ps5"] = (
                cheapest_low if cheapest_low == cheapest_high else None,
                "EUR/year",
                (
                    "Annual costs are reported as scenario-specific intervals."
                    if ranking
                    else ps5_reason
                ),
                {
                    "aom_outturn": _scope_outturn(region_areas),
                    "rows": [
                        *annual_costs,
                        {"section_id": "ps4", "reason": ps4_reason, **procurement},
                    ],
                    "ranking": ranking,
                    "lowest_annual_cost_low_eur": cheapest_low,
                    "lowest_annual_cost_high_eur": cheapest_high,
                },
            )
            for section, (value, unit, reason, stats) in results.items():
                scenario = "ps1" if section.startswith("j") else section
                study = studies.get((region, area_type, mode, scenario))
                opening_year = year
                if study is not None and section in {"ps1", "ps2", "ps3"}:
                    opening_year = study.opening_year
                if study is not None and section in {"j1", "j2", "j3", "ps4"}:
                    result = reviewed[(region, area_type, mode, scenario)]
                    field = {
                        "j1": "time_benefit",
                        "j2": "bcr",
                        "j3": "net_tonnes_saved",
                        "ps4": "operating_cost",
                    }[section]
                    # Partial reviewed evidence can contribute without
                    # erasing a component already supported by local schedules.
                    if result[field] is not None:
                        if section == "ps4":
                            stats["operating_cost_change_eur"] = result[field]
                            stats["operating_cost_opening_year"] = study.opening_year
                            stats["unavailable"].pop("operating_cost_change_eur", None)
                        else:
                            value = result[field]
                            opening_year = study.opening_year
                        stats["appraisal_source"] = study.url
                    if section == "j2":
                        for field in (
                            "pv_benefits", "pv_costs", "pv_net_public_expenditure",
                            "noise_benefit", "public_tax_loss",
                        ):
                            stats[field] = result[field]
                            if field in result["unavailable"]:
                                stats.setdefault("unavailable", {})[field] = (
                                    result["unavailable"][field]
                                )
                        if value is None and result["reason"]:
                            reason = result["reason"]
                        cases = [result["sensitivity"][case]["bcr"] for case in ("low", "high")]
                        if all(case is not None for case in cases):
                            stats["bcr_low"], stats["bcr_high"] = min(cases), max(cases)
                            stats["appraisal_source"] = study.url
                            opening_year = study.opening_year
                            if value is None:
                                reason = "The complete appraisal has sensitivity endpoints."
                    if section == "j3":
                        annual = study.forecasts.get(study.opening_year, study.annual)
                        opening_year = study.opening_year
                        price_reason = (
                            annual.fr_unavailable_money.get("carbon_price") if annual else None
                        )
                        price = annual.carbon_price if annual is not None else None
                        if price is None and price_reason is None:
                            price = carbon_unit_price(opening_year, profile)
                        stats["carbon_price"] = price
                        if price_reason:
                            for endpoint in ("low", "high"):
                                field = f"net_carbon_value_{endpoint}_eur"
                                stats[field] = None
                                stats["unavailable"][field] = price_reason
                        if price is None:
                            stats["unavailable"]["carbon_price"] = (
                                price_reason
                                or "The opening year precedes the Quinet 2025 trajectory."
                            )
                        stats["annual_carbon_benefit_eur"] = (
                            result["carbon_benefit"] if price is not None else None
                        )
                        if stats["annual_carbon_benefit_eur"] is None:
                            stats["unavailable"]["annual_carbon_benefit_eur"] = (
                                stats["unavailable"]["carbon_price"] if price is None
                                else result["unavailable"]["carbon_benefit"]
                            )
                        if value is None:
                            reason = result["unavailable"]["net_tonnes_saved"]
                        if mode == "bus" and annual is not None:
                            km = france_added_bus_vehicle_km(annual)
                            factor = annual.fr_bus_emission_factor
                            stats["incremental_bus_vehicle_km"] = km
                            stats["gross_bus_tonnes"] = france_bus_emissions_tonnes(km, factor)
                            stats["unavailable"]["incremental_bus_vehicle_km"] = (
                                "Needs scoped additional bus vehicle-km."
                            )
                            stats["unavailable"]["gross_bus_tonnes"] = (
                                stats["unavailable"]["incremental_bus_vehicle_km"] if km is None
                                else "Needs a cited emissions factor for the added bus fleet."
                            )
                            if factor is not None:
                                stats["incremental_bus_factor"] = factor.model_dump()
                            stats["bus_factor_sensitivity"] = bus_factor_sensitivity(
                                km, stats["unavailable"]["incremental_bus_vehicle_km"],
                            )
                missing = {field: reason for field, amount in stats.items() if amount is None}
                missing.update({
                    field: why for field, why in stats.get("unavailable", {}).items()
                    if field in missing
                })
                if section == "ps1" and ps1_scope_reason:
                    missing.update(dict.fromkeys(missing, ps1_scope_reason))
                if section == "ps1":
                    _frequency_effect_reasons(missing)
                    if mode == "all":
                        for field in (
                            "baseline_boardings", "additional_trips", "annual_time_benefit_eur",
                        ):
                            if field in missing:
                                missing[field] = demand_reason
                if mode == "all" and section in {"j1", "ps1"}:
                    for field in ("covered_annual_time_benefit_eur", "covered_additional_trips"):
                        if field in missing:
                            missing[field] = (
                                "Needs matching bus outturn and timed intervals on covered routes."
                            )
                if section == "ps2" and ps2_scope_reason:
                    missing["scoped_iris"] = ps2_scope_reason
                if section == "ps3" and ps3_scope_reason:
                    missing["scoped_iris"] = ps3_scope_reason
                if section == "ps4":
                    missing.update(procurement["unavailable"])
                if section == "j3" and screen["additional_trips"] is None:
                    trips_reason = (
                        demand_reason
                        if screen["baseline_boardings"] is None
                        else "Some below-target IRIS have untraced, excluded or zero "
                        f"scheduled {service} vehicle-km, so the full cohort cannot be priced."
                    )
                    for field in missing:
                        if field.startswith(("avoided_car_", "car_trips_replaced_")):
                            missing[field] = f"{CAR_DIVERSION_REASON} {trips_reason}"
                if section == "ps3":
                    missing.update(
                        {
                            field: "The published TAD range has no common source price year."
                            for field in ("benchmark_low", "benchmark_high")
                            if stats[field] is None
                        }
                    )
                if value is None:
                    missing["value"] = reason
                stats["unavailable"] = missing
                cited: dict[str, None] = {}
                stats = _move_cited(stats, cited)
                if cited:
                    stats["inputs_cited"] = list(cited)
                if value is None:
                    reason = stats["unavailable"]["value"]
                rows.append(
                    {
                        "section_id": section,
                        "region": region,
                        "urban_rural": area_type,
                        "mode": mode,
                        "opening_year": opening_year,
                        "price_year": base,
                        "unit": unit,
                        "value": value,
                        "reason": reason if value is None else None,
                        "benchmark_low": stats.get("benchmark_low"),
                        "benchmark_high": stats.get("benchmark_high"),
                        "stats_json": json.dumps(stats, allow_nan=False),
                    }
                )
    return rows


def _sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _build_mode(
    raw: Path,
    processed: Path,
    locator: IrisLocator,
    outturn: pd.DataFrame,
    routes: pd.DataFrame,
    studies: dict[SchemeKey, Scheme],
    *,
    tcu_2016: pd.DataFrame,
    utpf_unmatched: list[dict],
    mode: str,
    year: int,
    scratch: Path,
    selection: FeedSelection,
    week: pd.DatetimeIndex,
    reference_day: int,
    ademe: dict | None,
    area_data: pd.DataFrame,
    area_sha256: str,
    fallback_inputs: dict,
) -> tuple[pd.DataFrame, dict]:
    sources = raw / "schemes"
    polygons = raw / "fr1_iris_polygons_2154.parquet"
    aom_path = raw / "cerema_aom_2026" / "base-rt-2026.ods"
    areas_path = processed / f"iris_table_{mode}.parquet"
    routes_path = route_table_paths(processed.parent, mode)["route_geometries"]
    receipt = area_data.attrs.get("route_fallback", {})
    fingerprint = receipt.get("fingerprint") if receipt.get("inputs") == fallback_inputs else None
    route_lengths = read_route_lengths(processed, mode, fingerprint)
    supply, gaps, boarding_patterns, coverage = collect_supply(
        selection.paths,
        locator,
        routes,
        week,
        year,
        reference_day,
        scratch,
        mode=mode,
        route_lengths=route_lengths,
        access_areas=area_data,
    )
    # The reviewed route crosswalk attaches bus outturn only to its own routes.
    # Network totals remain in the validation report with scope/coverage reasons.
    # Calibration also needs every network of the AOM linked to a feed (FR-05c).
    unlinked = read_network_links(processed)
    allocated, validation = calibrate_outturn(
        supply, outturn, mode=mode, unlinked_networks=unlinked
    )
    validation = add_tcu_2016_sensitivity(
        validation, supply, tcu_2016, mode=mode, unlinked_networks=unlinked
    )
    mapped = allocated.dropna(subset=["iris_code"])
    measures = mapped.groupby("iris_code")[MILEAGE_COLUMNS].sum(min_count=1)
    # Missing authority evidence on a positive-distance contribution makes the
    # whole IRIS boarding baseline unavailable.
    contributing_boardings = mapped.loc[mapped["run_share"].gt(0)].groupby("iris_code")[
        "baseline_boardings"
    ]
    boardings = contributing_boardings.agg(_complete_sum)
    covered_boardings = contributing_boardings.sum(min_count=1)
    provenance = outturn_provenance(validation)
    day_gaps = gaps.loc[~gaps["evening"]]
    headways = day_gaps.groupby("iris_code")["headway"].median()
    wait_intervals = day_gaps.groupby("iris_code")["intervals"].sum().rename("gtfs_wait_intervals")
    areas = (
        area_data.join(measures, on="iris_code")
        .join(
            boardings.rename("baseline_boardings"),
            on="iris_code",
        )
        .join(headways.rename("headway_min"), on="iris_code")
        .join(wait_intervals, on="iris_code")
        .join(covered_boardings.rename("covered_baseline_boardings"), on="iris_code")
    )
    calibrated_aoms = sorted(validation.loc[validation["calibration_factor"].notna(), "aom_id"])
    covered_gaps = day_gaps.loc[day_gaps["aom_id"].isin(calibrated_aoms)].groupby("iris_code")
    areas = areas.join(
        covered_gaps.agg(
            covered_headway_min=("headway", "median"),
            covered_gtfs_wait_intervals=("intervals", "sum"),
        ), on="iris_code",
    )
    if "excluded_feed" in mapped:
        areas["excluded_schedule"] = areas["iris_code"].isin(
            mapped.loc[mapped["excluded_feed"].notna(), "iris_code"]
        )
    if "density_level" in areas:
        areas["density"] = areas["density_level"]
    if aom_path.exists():
        aoms = load_commune_aom(aom_path).set_index("com")
        commune = areas["com"]
        for key in ("aom_id", "aom_name"):
            areas[key] = commune.map(aoms[key]).fillna(
                commune.map(ARRONDISSEMENT_PARENT).map(aoms[key])
            )
    matched = mapped.dropna(subset=["aom_id"])[["iris_code", "aom_id"]].drop_duplicates()
    # Retain rejected local outturn as provenance even where no route belongs
    # to the reporting scope. Only the route crosswalk can allocate boardings.
    if "aom_id" in areas:
        rejected = {aom for aom, item in provenance.items() if item["calibration_reason"]}
        local = areas.loc[areas["aom_id"].isin(rejected), ["iris_code", "aom_id"]]
        matched = pd.concat([matched, local]).drop_duplicates()
    references = (
        matched.assign(aom_outturn=lambda frame: frame["aom_id"].map(provenance))
        .dropna(subset=["aom_outturn"])
        .groupby("iris_code")["aom_outturn"].agg(list)
    )
    areas = areas.join(references, on="iris_code")
    # Use the current reference-day observation for isolation. IRIS with no
    # timed daytime evidence retain unknown status, including when feeds are absent.
    daytime = gaps.loc[~gaps["evening"], "iris_code"]
    evening = gaps.loc[gaps["evening"], "iris_code"]
    areas["evening_isolated"] = (~areas["iris_code"].isin(evening)).where(
        areas["iris_code"].isin(daytime)
    )
    rows = section_rows(
        areas, year, studies, mode=mode, ademe=ademe, boarding_patterns=boarding_patterns,
        modal_supply=mapped.loc[mapped["run_share"].gt(0)],
    )
    fields = [
        *GEO_COLUMNS,
        *MILEAGE_COLUMNS,
        "calibrated_km",
        "baseline_boardings",
        "headway_min",
    ]
    fields.extend(
        c for c in ("route_type", "cost_mode", "excluded_feed", "mileage_reason") if c in allocated
    )
    area_km = allocated.join(headways.rename("headway_min"), on="iris_code")[fields]
    combined = pd.concat(
        [
            pd.DataFrame(rows).assign(record_type="section"),
            area_km.assign(record_type="iris_mileage", mode=mode, opening_year=year),
            validation.assign(record_type="aom_validation", mode=mode, opening_year=year),
        ],
        ignore_index=True,
    )
    return combined, {
        **coverage,
        "service_sha256": scheme_service_sha256(area_data),
        "outturn_scope": OUTTURN_SCOPE,
        "outturn_central": UTPF_CENTRAL,
        "outturn_sensitivity": "Cerema TCU 2016",
        "utpf_networks_without_aom": utpf_unmatched,
        "outturn_rows": len(outturn),
        "calibrated_aoms": calibrated_aoms,
        "aom_coverage_band": None,
        "aom_coverage_band_reason": COVERAGE_BAND_REASON,
        "mileage_all_traces_km": float(supply["scheduled_km"].sum()),
        "mileage_allocated_iris_km": float(mapped["scheduled_km"].sum()),
        "mileage_straight_line_iris_km": float(mapped["straight_line_km"].sum()),
        "annual_untraced_runs": float(supply["untraced_run_share"].sum()),
        "source_files": {
            p.name: _sha256(p)
            for p in (
                raw / MANIFEST_NAME,
                raw / CATALOGUE_NAME,
                polygons,
                aom_path,
                sources / "SOURCES.txt",
                processed / "aom_outturn.csv",
                processed / "bus_route_scope.csv",
                processed / LINKS_CSV,
                raw / utpf.UTPF_SUBDIR / utpf.NETWORKS_CSV,
                raw / utpf.UTPF_SUBDIR / utpf.CROSSWALK_CSV,
                sources / BHNS_ROUTES_CSV,
            )
            if p.exists()
        } | {areas_path.name: area_sha256},
        "route_length_fallback_fingerprint": fingerprint if route_lengths else None,
        "route_length_fallback_file": routes_path.name if route_lengths else None,
    }


def build(
    raw: Path,
    processed: Path,
    output: Path,
    *,
    year: int,
    scratch: Path,
    selection: FeedSelection | None = None,
) -> None:
    selection = selection if selection is not None else select_nap_feeds(raw / "nap_gtfs")
    reference_date = selection.require_weekday()
    week = sample_week(reference_date)
    local, routes = read_outturn(raw / "schemes", processed)
    networks, utpf_url = read_utpf_source(raw)
    outturn, tcu_2016, utpf_unmatched = central_outturn(
        networks, local, utpf_url, bhns_routes=read_bhns_routes(raw / "schemes"),
    )
    # Stops are placed on the pinned IGN CONTOURS-IRIS edition, the IRIS grid of RP 2023.
    polygons = pinned_iris_polygons(raw)
    locator = IrisLocator.load(raw / "fr1_iris_polygons_2154.parquet")
    studies = (
        {key: _common_price_scheme(study)
         for key, study in load_schemes(processed.parent, "france").items()}
        if processed.name == "france"
        else {}
    )
    ademe = ademe_carbon_evidence(raw)
    fallback_inputs = route_fallback_inputs(
        selection, polygons["parquet_sha256"],
    )
    area_data, area_sha256 = {}, {}
    for mode in FR_MODES:
        contents = (processed / f"iris_table_{mode}.parquet").read_bytes()
        area_data[mode] = pd.read_parquet(BytesIO(contents))
        area_sha256[mode] = hashlib.sha256(contents).hexdigest()
    verify_weekday_bus_subset(area_data)
    frames, mode_metadata = [], {}
    for mode in FR_MODES:
        with TemporaryDirectory(dir=scratch) as directory:
            frame, mode_metadata[mode] = _build_mode(
                raw, processed, locator, outturn, routes, studies, tcu_2016=tcu_2016,
                utpf_unmatched=utpf_unmatched, mode=mode, year=year,
                scratch=Path(directory), selection=selection, week=week,
                reference_day=pd.Timestamp(reference_date).dayofweek, ademe=ademe,
                area_data=area_data[mode], area_sha256=area_sha256[mode],
                fallback_inputs=fallback_inputs,
            )
        frames.append(frame)
    if studies:
        frames.append(pd.DataFrame([
            {
                "region": study.region,
                "urban_rural": study.urban_rural,
                "mode": study.mode,
                "section_id": study.scenario,
                "record_type": "appraisal_input",
                "opening_year": study.opening_year,
                "price_year": study.price_year,
                "stats_json": study.model_dump_json(),
            }
            for study in studies.values()
        ]))
    combined = pd.concat(frames, ignore_index=True)
    numeric = [
        "value",
        "benchmark_low",
        "benchmark_high",
        *MILEAGE_COLUMNS,
        "calibrated_km",
        "baseline_boardings",
        "headway_min",
        "coverage_ratio",
        "vehicle_km",
        "boardings",
        "boardings_per_vehicle_km",
        "raw_implied_boardings",
        "tcu_2016_boardings",
        "tcu_2016_vehicle_km",
        "tcu_2016_raw_implied_boardings",
        "tcu_2016_calibration_factor",
    ]
    for column in numeric:
        combined[column] = pd.to_numeric(combined[column], errors="raise").astype(float)
    metadata = {
        **mode_metadata["bus"],
        "appraisal_method_sha256": appraisal_method_sha256(),
        "feed_selection": selection.catalogue_provenance,
        "reference_date": reference_date,
        "service_snapshot": selection.service_snapshot(),
        "bus_service_sha256": mode_metadata["bus"]["service_sha256"],
        "service_sha256_by_mode": {
            mode: entry["service_sha256"] for mode, entry in mode_metadata.items()
        },
        "mode_coverage": mode_metadata,
        "sample_week": week.strftime("%Y-%m-%d").tolist(),
        "source_urls": {"nap": NAP_URL, "aom": AOM_FILE_URL},
    }
    table = pa.Table.from_pandas(combined, preserve_index=False)
    table = table.replace_schema_metadata(
        {
            **(table.schema.metadata or {}),
            SCHEME_METADATA: json.dumps(metadata).encode(),
        },
    )
    if shutil.disk_usage(output.parent).free < MIN_FREE_BYTES:
        raise OSError("France schemes require at least 5 GiB of free disk space")
    with TemporaryDirectory(dir=output.parent) as folder:
        candidate = Path(folder) / output.name
        pq.write_table(table, candidate)
        candidate.replace(output)
    logger.info(
        "France schemes wrote {} rows to {}. Active feeds by mode: {}. Calibrated AOMs: {}.",
        len(combined), output,
        {mode: entry["active_feeds"] for mode, entry in mode_metadata.items()},
        {mode: entry["calibrated_aoms"] for mode, entry in mode_metadata.items()},
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, default=Path("data/raw/france"))
    parser.add_argument("--processed", type=Path, default=Path("data/processed/france"))
    parser.add_argument(
        "--output", type=Path, default=Path("data/processed/france/schemes.parquet")
    )
    parser.add_argument("--opening-year", type=int, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="france-schemes-") as temp:
        build(
            args.raw,
            args.processed,
            args.output,
            year=args.opening_year,
            scratch=Path(temp),
        )


if __name__ == "__main__":
    main()
