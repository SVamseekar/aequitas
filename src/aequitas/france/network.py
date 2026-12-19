"""NAP route-level network: the France counterpart of England's route tables.

England ships three route intermediates (``route_geometries``,
``route_trip_frequency``, ``route_urban_rural``) and the stats builders read
them. This module builds the same three frames from the harvested NAP GTFS
zips, so the same templates and charts render for France.

Method (each step mirrors the England function named in brackets)

* **length_km** [``route_geometry.compute_route_geometries``]: haversine length
  of the longest stop-aligned ``shapes.txt`` extent used by an active trip.
  Routes with no usable shape fall back to the haversine length of the ordered
  ``stop_times`` stops of their longest active trip. ``length_source`` records
  which. GTFS distances locate calls on the shape in the publisher’s units.
* **stop_count**: unique stops over the route's active trips.
* **n_trips_per_day** [``route_trip_frequency``]: departures on the national
  weekday reference date (``core.gtfs_calendar``); ``frequencies.txt`` templates
  count by departures. Saturday/Sunday counts are kept beside it.
* **urban/rural/mixed** [``route_urban_rural._classify_route``]: >80 % of the
  route's classified stops in INSEE grille de densité 2025 levels 1–4 is urban,
  >80 % in levels 5–7 rural, otherwise mixed. Stops without a density level are
  left out of the shares; a route with none is ``NaN`` (unclassified), not rural.
* **cross_aom** [``cross_la``]: stops fall in communes of two or more distinct
  AOM (Cerema *Base nationale des AOM* 2026, composition communale).
* **HHI** [``market_concentration``]: route shares per operator, 0–10,000.
  Operators are matched on normalised agency name across feeds.

Stops are placed within the official IGN IRIS polygons that form each commune,
with INSEE COG parent communes used for density and Cerema membership.

Overlapping AOM/regional feeds are de-duplicated trip by trip before anything is
counted (see ``process.deduplicate_trips``).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import unicodedata
import zipfile
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4
from xml.etree import ElementTree

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
from loguru import logger
from scipy.spatial import cKDTree

from aequitas.core.gtfs_calendar import (
    NATIONAL_REFERENCE_DATES,
    REFERENCE_DATE_REASONS,
    REFERENCE_DATES,
    _gtfs_seconds,
    departure_minutes,
    read_frequencies,
    reference_date_overrides,
    trip_departure_counts,
    unavailable_day_types,
)
from aequitas.france.constants import (
    ALL_PT_ROUTE_TYPES,
    BUS_ROUTE_TYPES,
    COG_GEOGRAPHY_YEAR,
    REGION_NAME_BY_SLUG,
    REGION_SLUG_BY_CODE,
    URBAN_DENSITY_MAX,
)
from aequitas.france.destinations import atomic_json, atomic_parquet
from aequitas.france.feed_selection import FeedSelection, select_nap_feeds
from aequitas.france.gtfs_repair import ScheduleFeed
from aequitas.france.nap_harvest import sha256_file
from aequitas.france.process import (
    _CALENDAR_COLUMNS,
    ARRONDISSEMENT_PARENT,
    DAY_TYPES,
    _l93_xy,
    calendar_view,
    deduplicate_scans,
    feed_sha256,
    mark_cache_used,
    nap_cache_version,
    route_types_for,
    supply_reference_dates,
    supply_trip_flags,
    weekday_bus_rows,
)
from aequitas.processing.route_geometry import _haversine_km

SCAN_VERSION = 14  # On-demand (TAD) trip flag, NL U-flex rule (FR-10t).
# Previous: 13 — Shape speed check reads minute-rounded times as MobilityData does.
# Stop / shape points outside this box (0,0 placeholders, swapped or truncated values) are
# treated as missing; it still spans every country a French route reaches (GB to Poland).
COORD_BOX = (35.0, 72.0, -25.0, 45.0)  # lat min, lat max, lon min, lon max
SHAPE_MAX_RATIO = 3.0
SHAPE_MIN_RATIO = 0.5
# MobilityData stop_too_far_from_shape, stops_match_shape_out_of_order and distance rules:
# https://gtfs-validator.mobilitydata.org/rules.html
# https://gtfs.org/documentation/schedule/reference/#shapestxt
SHAPE_STOP_OFFSET_M = 100.0
SHAPE_EQUAL_DISTANCE_M = 1.11
SHAPE_DISTANCE_OVERRUN_M = 11.1
_SHAPE_PROJECTION_CANDIDATES = 128
# Squared stop offsets (m²) are compared on this binary grid. Repeated visits on a retraced
# shape tie exactly in theory, but x86-64 and arm64 round them a few ULP apart. Multiples
# of 2**-20 add exactly in float64, so the documented tie rule decides on every CPU.
_SHAPE_OFFSET_GRID_M2 = 2.0**-20
# MobilityData fast_travel_between_consecutive_stops / fast_travel_between_far_stops, applied
# to measured shape legs with the validator's minute-rounding time rule
# (StopTimeTravelSpeedValidator.getTimeBetweenStops, see _schedule_seconds).
SHAPE_SPEED_KPH = {0: 100, 1: 150, 2: 500, 3: 150, 4: 80, 5: 30, 6: 50, 7: 50, 11: 150, 12: 150}
SHAPE_FAR_SPAN_KM = 10.0
URBAN_SHARE_THRESHOLD = 0.8  # route_urban_rural._URBAN_RURAL_THRESHOLD
TOP_N = 5  # route_frequency._TOP_N
_PT = frozenset(ALL_PT_ROUTE_TYPES)
AOM_SHEET = "RT_2026_composition_communale"
AOM_URL = "https://www.data.gouv.fr/api/1/datasets/r/73d0cdbb-cd5e-48df-8159-386a93d1ceae"
AOM_FILE_URL = (
    "https://static.data.gouv.fr/resources/liste-et-composition-des-autorites-organisatrices-"
    "de-la-mobilite-aom/20260716-092939/base-rt-2026.ods"
)


# --------------------------------------------------------------------------- geography


@dataclass
class FrGeography:
    """Indexed coverage by IGN polygons, with attributes by INSEE commune."""

    com: np.ndarray
    region: np.ndarray
    density: pd.Series
    aom_id: pd.Series
    aom_name: pd.Series
    _tree: shapely.STRtree = field(repr=False)

    @classmethod
    def from_tables(
        cls, polygons: gpd.GeoDataFrame, density: pd.DataFrame | None = None,
        aom: pd.DataFrame | None = None,
    ) -> FrGeography:
        """Index IRIS polygons with their commune codes and régions in Lambert-93."""
        polygons = polygons.to_crs(2154).sort_values("iris_code")
        commune = polygons["com"].replace(ARRONDISSEMENT_PARENT)
        region_by_name = {name: slug for slug, name in REGION_NAME_BY_SLUG.items()}
        region = polygons["region"].replace(region_by_name)
        dens = pd.Series(dtype=float)
        if density is not None and not density.empty:
            dens = density.drop_duplicates("com").set_index("com")["density_level"].astype(float)
            dens = dens.where(dens.between(1, 7))
        a_id, a_name = pd.Series(dtype=object), pd.Series(dtype=object)
        if aom is not None and not aom.empty:
            a = aom.drop_duplicates("com").set_index("com")
            a_id, a_name = a["aom_id"].astype("string"), a["aom_name"].astype("string")
        return cls(
            com=commune.to_numpy(dtype=object), region=region.to_numpy(dtype=object),
            density=dens, aom_id=a_id, aom_name=a_name,
            _tree=shapely.STRtree(polygons.geometry.array),
        )

    def assign(self, lat: np.ndarray, lon: np.ndarray) -> pd.DataFrame:
        """Look up each stop by coverage, including polygon edges."""
        pts = _l93_xy(np.asarray(lat, float), np.asarray(lon, float))
        valid = np.isfinite(pts).all(axis=1)
        points, polygons = self._tree.query(shapely.points(pts[valid]), predicate="covered_by")
        # When polygons share an edge, use the lowest IRIS code, as in the area partition.
        matches = np.full(len(pts), len(self.com), dtype=int)
        np.minimum.at(matches, np.flatnonzero(valid)[points], polygons)
        hit = matches < len(self.com)
        com = pd.Series(None, index=range(len(pts)), dtype=object)
        region = com.copy()
        com.loc[hit] = self.com[matches[hit]]
        region.loc[hit] = self.region[matches[hit]]
        out = pd.DataFrame({
            "com": com,
            "region": region,
            "density_level": com.map(self.density),
            "aom_id": com.map(self.aom_id),
            "aom_name": com.map(self.aom_name),
        })
        reasons: dict[int, dict[str, str]] = defaultdict(dict)
        for column, message in (
            ("com", "No INSEE commune code for the containing polygon."),
            ("region", "No région code for the containing polygon."),
            ("density_level", "No INSEE density level for the containing commune."),
            ("aom_id", "No Cerema AOM membership for the containing commune."),
            ("aom_name", "No Cerema AOM name for the containing commune."),
        ):
            for index in np.flatnonzero(out[column].isna() & hit):
                reasons[index][column] = message
        outside = dict.fromkeys(out.columns, "Stop outside the official commune polygons.")
        missing = dict.fromkeys(out.columns, "Stop coordinates are unavailable.")
        for index in np.flatnonzero(~hit):
            reasons[index] = (outside if valid[index] else missing).copy()
        out["unavailable"] = pd.Series(reasons, index=out.index, dtype=object)
        return out


def read_ods_sheet(path: Path, sheet: str, columns: Mapping[str, str]) -> pd.DataFrame:
    """Stream one sheet of an .ods file (odfpy is not a dependency).

    ``columns`` maps wanted header text (matched after whitespace/accents are
    normalised) to the output name. Cell text is taken as displayed.
    """
    table = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
    text_p = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}p"
    want = {_norm(k): v for k, v in columns.items()}
    rows: list[list[str]] = []
    header: list[str] | None = None
    keep: dict[int, str] = {}
    in_sheet = False
    with zipfile.ZipFile(path) as zf, zf.open("content.xml") as fh:
        for event, el in ElementTree.iterparse(fh, events=("start", "end")):
            if event == "start" and el.tag == table + "table":
                in_sheet = el.get(table + "name") == sheet
            elif event == "end" and el.tag == table + "table":
                if in_sheet:
                    break
                el.clear()
            elif event == "end" and in_sheet and el.tag == table + "table-row":
                repeat = int(el.get(table + "number-rows-repeated", "1"))
                cells: list[str] = []
                for cell in el.findall(table + "table-cell"):
                    n = int(cell.get(table + "number-columns-repeated", "1"))
                    txt = "".join("".join(p.itertext()) for p in cell.findall(text_p))
                    cells.extend([txt] * min(n, 60))
                el.clear()
                if not any(cells):
                    if repeat > 50:
                        break
                    continue
                if header is None:
                    header = cells
                    keep = {i: want[_norm(h)] for i, h in enumerate(header) if _norm(h) in want}
                    missing = set(want.values()) - set(keep.values())
                    if missing:
                        raise ValueError(f"{sheet}: columns not found {sorted(missing)}")
                    continue
                rows.append([cells[i] if i < len(cells) else "" for i in keep])
    return pd.DataFrame(rows, columns=list(keep.values()))


def _norm(text: object) -> str:
    s = unicodedata.normalize("NFKD", str(text))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def load_commune_aom(ods_path: Path, cache_dir: Path | None = None) -> pd.DataFrame:
    """commune INSEE -> AOM (Cerema Base nationale des AOM, composition communale)."""
    cache = None
    if cache_dir is not None:
        key = f"{nap_cache_version()}:{sha256_file(ods_path)}"
        cache = cache_dir / f"commune_aom_{hashlib.sha256(key.encode()).hexdigest()}.parquet"
        if cache.exists():
            return pd.read_parquet(cache)
    raw = read_ods_sheet(
        ods_path, AOM_SHEET,
        {"N° INSEE": "com", "N° SIRENAOM": "aom_id", "Nom de l’AOM": "aom_name"},
    )
    raw["com"] = raw["com"].str.strip().str.zfill(5)
    raw = raw[raw["com"].str.match(r"^[0-9AB]{5}$") & raw["aom_id"].str.strip().ne("")]
    out = raw.assign(aom_id=raw["aom_id"].str.strip()).drop_duplicates("com").reset_index(drop=True)
    if cache is not None:
        atomic_parquet(out, cache)
    logger.info("Cerema AOM: {} communes, {} AOM", len(out), out["aom_id"].nunique())
    return out


def load_geography(raw_dir: Path, cache_dir: Path | None = None) -> FrGeography:
    """Official IGN/INSEE polygons, INSEE density 2025 and the Cerema AOM base."""
    from aequitas.france.demographics import build_iris_geography, read_density

    from aequitas.france.download import read_pinned_iris_polygons

    fr_raw = Path(raw_dir) / "france"
    shapes, _receipt = read_pinned_iris_polygons(fr_raw)
    cog = pd.read_csv(fr_raw / f"fr1_cog_{COG_GEOGRAPHY_YEAR}.csv", dtype=str)
    polygons = build_iris_geography(shapes, cog)
    density = None
    dens_path = fr_raw / "fr1_density_2025.xlsx"
    if dens_path.exists():
        density = read_density(dens_path)
    aom = None
    ods = fr_raw / "cerema_aom_2026" / "base-rt-2026.ods"
    download = fr_raw / "cerema_aom_2026.bin"
    if download.is_file():
        ods = download
    if ods.exists():
        aom = load_commune_aom(ods, cache_dir)
    else:
        logger.warning("Cerema AOM base missing at {}: cross_aom stays null", ods)
    return FrGeography.from_tables(polygons, density, aom)


# --------------------------------------------------------------------------- GTFS streaming


def _iter_frames(
    zf: zipfile.ZipFile, member: str, columns: list[str], *, keep_trips: set[str] | None = None,
    use_arrow: bool = True,
) -> Iterator[pd.DataFrame]:
    """Stream string columns of one GTFS table, optionally restricted to ``trip_id`` in ``keep_trips``."""
    with zf.open(member) as fh:
        header = set(pd.read_csv(
            fh, nrows=0, dtype=str, keep_default_na=False, encoding="utf-8-sig",
        ).columns)
    cols = [c for c in columns if c in header]
    if not cols:
        return
    if use_arrow:
        import pyarrow as pa
        import pyarrow.compute as pc
        import pyarrow.csv as pacsv

        values = pa.array(sorted(keep_trips)) if keep_trips is not None and "trip_id" in cols else None
        with zf.open(member) as fh:
            reader = pacsv.open_csv(
                fh,
                read_options=pacsv.ReadOptions(block_size=1 << 26, encoding="utf-8-sig"),
                parse_options=pacsv.ParseOptions(newlines_in_values=True),
                convert_options=pacsv.ConvertOptions(
                    include_columns=cols, column_types=dict.fromkeys(cols, pa.string()),
                    strings_can_be_null=False,
                ),
            )
            for batch in reader:
                tbl = pa.Table.from_batches([batch])
                if values is not None:
                    tbl = tbl.filter(pc.is_in(tbl["trip_id"], value_set=values))
                if tbl.num_rows:
                    yield tbl.to_pandas()
        return
    with zf.open(member) as fh:
        for chunk in pd.read_csv(
            fh, usecols=cols, dtype=str, keep_default_na=False, chunksize=400_000, encoding="utf-8-sig",
        ):
            if keep_trips is not None and "trip_id" in chunk:
                chunk = chunk[chunk["trip_id"].isin(keep_trips)]
            if len(chunk):
                yield chunk


def _partials(
    key: pd.Series, seq: np.ndarray, lat: np.ndarray, lon: np.ndarray,
    extras: Mapping[str, pd.Series] | None = None,
) -> pd.DataFrame:
    """Per-key first/last point, row count and polyline length of one batch.

    Rows are ordered by (key, seq). Points without coordinates are stepped over: the length
    is the sum of legs between consecutive points that have them.
    """
    codes, uniques = pd.factorize(key, sort=False)
    order = np.lexsort((seq, codes))
    codes, seq = codes[order], seq[order]
    lat, lon = lat[order], lon[order]
    n = len(codes)
    starts = np.r_[0, np.flatnonzero(codes[1:] != codes[:-1]) + 1]
    ends = np.r_[starts[1:], n] - 1
    # Length runs between consecutive points that have coordinates, stepping over the others.
    valid = np.flatnonzero(np.isfinite(lat) & np.isfinite(lon))
    per_code = np.zeros(len(uniques))
    if len(valid) > 1:
        a, b = valid[:-1], valid[1:]
        d = _haversine_km(lat[a], lon[a], lat[b], lon[b])
        same = codes[a] == codes[b]
        per_code = np.bincount(codes[b][same], weights=d[same], minlength=len(uniques))
    out = pd.DataFrame({
        "key": uniques[codes[starts]], "first_seq": seq[starts], "last_seq": seq[ends],
        "first_lat": lat[starts], "first_lon": lon[starts],
        "last_lat": lat[ends], "last_lon": lon[ends],
        "n": ends - starts + 1, "length_km": per_code[codes[starts]],
    })
    for name, col in (extras or {}).items():
        vals = col.to_numpy()[order]
        out[f"first_{name}"] = vals[starts]
        out[f"last_{name}"] = vals[ends]
    return out


def _combine_partials(parts: list[pd.DataFrame]) -> pd.DataFrame:
    """Join batch partials of keys split across batches (sorted files: legs between batches added)."""
    if not parts:
        return pd.DataFrame()
    allp = pd.concat(parts, ignore_index=True)
    dup = allp["key"].duplicated(keep=False)
    single, multi = allp[~dup], allp[dup]
    if multi.empty:
        return single.reset_index(drop=True)
    rows = []
    for key, grp in multi.sort_values(["key", "first_seq"]).groupby("key", sort=False):
        first, last = grp.iloc[0], grp.iloc[-1]
        overlap = (grp["first_seq"].to_numpy()[1:] <= grp["last_seq"].to_numpy()[:-1]).any()
        length = np.nan
        if not overlap:
            joins = _haversine_km(
                grp["last_lat"].to_numpy()[:-1], grp["last_lon"].to_numpy()[:-1],
                grp["first_lat"].to_numpy()[1:], grp["first_lon"].to_numpy()[1:],
            )
            length = float(grp["length_km"].sum() + np.nansum(joins))
        rec = first.to_dict()
        rec.update({c: last[c] for c in last.index if c.startswith("last_")})
        rec.update(key=key, n=int(grp["n"].sum()), length_km=length)
        rows.append(rec)
    return pd.concat([single, pd.DataFrame(rows)], ignore_index=True)


def _sane_coords(lat: np.ndarray, lon: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """NaN for any point outside ``COORD_BOX`` (both coordinates, so a leg never uses half a point)."""
    lat_lo, lat_hi, lon_lo, lon_hi = COORD_BOX
    ok = (lat >= lat_lo) & (lat <= lat_hi) & (lon >= lon_lo) & (lon <= lon_hi)
    return np.where(ok, lat, np.nan), np.where(ok, lon, np.nan)


def _read_csv_ids(zf: zipfile.ZipFile, member: str, columns: list[str]) -> pd.DataFrame:
    with zf.open(member) as fh:
        return pd.read_csv(
            fh, dtype=str, keep_default_na=False, encoding="utf-8-sig",
            usecols=lambda c: c in set(columns), low_memory=False,
        )


def _clean_name(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _published_shape_distance(rows: pd.DataFrame) -> pd.Series:
    source = rows.get("shape_dist_traveled", pd.Series("", index=rows.index))
    values = pd.to_numeric(source, errors="coerce")
    return values.mask(values.isna() & source.str.strip().ne(""), np.inf)


def _nearby_shape_segments(
    points: np.ndarray, stops: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Shortlist nearby segments and bound the offset of every omitted segment."""
    midpoints = (points[:-1] + points[1:]) / 2
    half_lengths = np.linalg.norm(np.diff(points, axis=0), axis=1) / 2
    # Compare midpoints of similarly sized segments so long edges cannot obscure short ones.
    length_groups = np.frexp(np.maximum(half_lengths, SHAPE_STOP_OFFSET_M / 2))[1]
    candidates = []
    omitted = np.full(len(stops), np.inf)
    # Account for rounding of distances between projected coordinates at the window edge.
    rounding = 8 * np.spacing(max(np.abs(points).max(), np.abs(stops).max()))
    for group in np.unique(length_groups):
        segments = np.flatnonzero(length_groups == group)
        max_half_length = half_lengths[segments].max()
        radius = SHAPE_STOP_OFFSET_M + max_half_length + rounding
        count = min(len(segments), _SHAPE_PROJECTION_CANDIDATES + 1)
        distances, indices = cKDTree(midpoints[segments]).query(
            stops, k=np.arange(1, count + 1), distance_upper_bound=radius,
        )
        if count > _SHAPE_PROJECTION_CANDIDATES:
            np.minimum(omitted, distances[:, -1] - max_half_length, out=omitted)
        candidates.append(np.r_[segments, -1][indices[:, :_SHAPE_PROJECTION_CANDIDATES]])
    return np.concatenate(candidates, axis=1), np.maximum(omitted - rounding, 0)


def _shape_projections(
    points: np.ndarray, km: np.ndarray, stops: np.ndarray,
    candidates: np.ndarray | None = None,
) -> Iterator[tuple[np.ndarray, np.ndarray]]:
    """Find each nearby local visit, including repeated visits to the same stop."""
    if not len(stops):
        return
    vectors = np.diff(points, axis=0)
    squared_lengths = np.sum(vectors**2, axis=1)
    leg_km = np.diff(km)
    if candidates is None:
        tree = shapely.STRtree(shapely.linestrings(np.stack((points[:-1], points[1:]), axis=1)))
        windows = shapely.box(
            *np.nextafter(stops - SHAPE_STOP_OFFSET_M, -np.inf).T,
            *np.nextafter(stops + SHAPE_STOP_OFFSET_M, np.inf).T,
        )
        nearby = (np.sort(tree.query(window)) for window in windows)
    else:
        # Keep both incident segments when testing whether a vertex is a local visit.
        nearby = (
            np.unique(np.clip(segments[segments >= 0, None] + [-1, 0, 1], 0, len(vectors) - 1))
            for segments in candidates
        )
    for stop, segments in zip(stops, nearby, strict=True):
        if not len(segments):
            yield np.empty(0), np.empty(0)
            continue
        relative = stop - points[segments]
        local_vectors = vectors[segments]
        fraction = np.sum(relative * local_vectors, axis=1) / squared_lengths[segments]
        interior = (fraction > 0) & (fraction < 1)
        # A vertex inside the offset threshold has both incident segments in the query.
        arrives_at_vertex = np.r_[False, (np.diff(segments) == 1) & (fraction[:-1] >= 1)]
        vertices = segments[(arrives_at_vertex | (segments == 0)) & (fraction <= 0)]
        if segments[-1] == len(vectors) - 1 and fraction[-1] >= 1:
            vertices = np.r_[vertices, len(vectors)]
        positions = np.r_[km[vertices], (km[segments] + fraction * leg_km[segments])[interior]]
        squared = np.r_[
            np.sum((points[vertices] - stop)**2, axis=1),
            np.sum((relative - fraction[:, None] * local_vectors)[interior]**2, axis=1),
        ]
        near = squared <= SHAPE_STOP_OFFSET_M**2
        order = np.argsort(positions[near])
        yield positions[near][order], squared[near][order]


def _grid_offsets(
    squared: np.ndarray, rounding: Callable[[np.ndarray], np.ndarray] = np.round,
) -> np.ndarray:
    """Snap squared offsets to ``_SHAPE_OFFSET_GRID_M2``. Scaling by a power of two is exact."""
    return rounding(squared / _SHAPE_OFFSET_GRID_M2) * _SHAPE_OFFSET_GRID_M2


def _ordered_projections(
    matches: list[tuple[np.ndarray, np.ndarray]], direction: int,
) -> tuple[float, np.ndarray] | None:
    """Minimize squared offset with strictly ordered visits in one direction."""
    matches = [(positions, _grid_offsets(offsets)) for positions, offsets in matches]
    if direction == -1:
        matches = [(-positions[::-1], offsets[::-1]) for positions, offsets in matches]
    previous, costs = matches[0]
    predecessors = []
    for positions, offsets in matches[1:]:
        # Each candidate can follow any earlier position. Reuse the cheapest prefix.
        best = np.minimum.accumulate(costs)
        prefix = np.maximum.accumulate(np.where(costs == best, np.arange(len(costs)), 0))
        limit = np.searchsorted(previous, positions, side="left") - 1
        predecessors.append(prefix[np.maximum(limit, 0)])
        costs = offsets + np.where(limit >= 0, best[np.maximum(limit, 0)], np.inf)
        previous = positions
    selected = int(np.argmin(costs))
    cost = float(costs[selected])
    if not np.isfinite(cost):
        return None
    positions = [previous[selected]]
    for (previous, _), links in zip(reversed(matches[:-1]), reversed(predecessors), strict=True):
        selected = links[selected]
        positions.append(previous[selected])
    return cost, np.array(positions[::-1])


def _match_shape(
    points: np.ndarray, km: np.ndarray, published: np.ndarray, calls: np.ndarray,
) -> tuple[np.ndarray | None, str | None]:
    """Locate ordered stop calls along the traversed part of one shape."""
    known = np.isfinite(published)
    shape_distance = published[known]
    known_km = km[known]
    delta = np.diff(shape_distance)
    if (
        np.isinf(published).any() or np.any(shape_distance < 0) or np.any(delta < 0)
        or np.any((delta == 0) & (np.diff(known_km) * 1000 > SHAPE_EQUAL_DISTANCE_M))
    ):
        return None, "invalid_shape_distance"
    distance = calls[:, 2]
    stop_distance = distance[np.isfinite(distance)]
    if np.isinf(distance).any() or np.any(stop_distance < 0) or np.any(np.diff(stop_distance) <= 0):
        return None, "invalid_stop_distance"
    if not np.isfinite(calls[:, :2]).all():
        return None, "missing_stop_coordinates"

    distinct = np.r_[True, np.diff(km) > 0]
    distinct_km, distinct_points = km[distinct], points[distinct]
    dimensions = np.ascontiguousarray(distinct_points.T)
    use_distances = known[0] and known[-1] and shape_distance[-1] > shape_distance[0]
    anchored = use_distances & np.isfinite(distance)
    stops = calls[~anchored, :2]
    candidates, omitted = None, np.full(len(stops), np.inf)
    if len(stops) and len(distinct_points) - 1 > _SHAPE_PROJECTION_CANDIDATES:
        candidates, omitted = _nearby_shape_segments(distinct_points, stops)
    geometry = _shape_projections(distinct_points, distinct_km, stops, candidates)
    matches = []
    for index, (x, y, value) in enumerate(calls):
        stop = np.array([x, y])
        if anchored[index]:
            if value < shape_distance[0]:
                return None, "stop_distance_outside_shape"
            if value > shape_distance[-1]:
                if (
                    index != len(calls) - 1
                    or np.linalg.norm(points[-1] - stop) >= SHAPE_DISTANCE_OVERRUN_M
                ):
                    return None, "stop_distance_outside_shape"
                position = km[-1]
            else:
                position = np.interp(value, shape_distance, known_km)
            xy = np.array([np.interp(position, distinct_km, dim) for dim in dimensions])
            squared = float(np.sum((xy - stop)**2))
            if squared > SHAPE_STOP_OFFSET_M**2:
                return None, "stop_too_far_from_shape_using_distance"
            match = (np.array([position]), np.array([squared]))
        else:
            match = next(geometry)
            if not len(match[0]) and candidates is not None:
                # A long segment can be close even when its midpoint misses the shortlist.
                match = next(_shape_projections(distinct_points, distinct_km, stop[None, :]))
            if not len(match[0]):
                return None, "stop_too_far_from_shape"
        matches.append(match)

    ordered = _ordered_shape_match(matches, anchored.any())
    if np.any(omitted <= SHAPE_STOP_OFFSET_M):
        # Any better (or tied) assignment must contain at least one omitted projection.
        # Compare against a lower bound on that assignment before returning the shortcut.
        # Bound the gridded costs that _ordered_projections compares. Flooring keeps the
        # omitted projections' bound below their gridded offsets.
        best_offsets = np.array([_grid_offsets(offsets).min() for _, offsets in matches])
        omitted_offsets = np.full(len(matches), np.inf)
        omitted_offsets[~anchored] = _grid_offsets(omitted**2, np.floor)
        lower = np.minimum(best_offsets, omitted_offsets)
        alternative = lower.sum() + (omitted_offsets - lower).min()
        if (
            ordered is None or ordered[0] >= alternative
            or np.isclose(ordered[0], alternative, rtol=1e-12)
        ):
            geometry = _shape_projections(distinct_points, distinct_km, stops)
            matches = [
                match if anchor else next(geometry)
                for match, anchor in zip(matches, anchored, strict=True)
            ]
            ordered = _ordered_shape_match(matches, anchored.any())
    if ordered is None:
        return None, "stops_match_shape_out_of_order"
    return ordered[1], None


def _ordered_shape_match(
    matches: list[tuple[np.ndarray, np.ndarray]], anchored: bool,
) -> tuple[float, np.ndarray] | None:
    forward = _ordered_projections(matches, 1)
    reverse = None if anchored else _ordered_projections(matches, -1)
    choices = (match for match in (forward, reverse) if match is not None)
    return min(choices, default=None, key=lambda match: match[0])


def _shape_turnbacks(points: np.ndarray, km: np.ndarray) -> np.ndarray:
    """Locate retraced edges, allowing a connector within the distance tolerance at the tip."""
    distinct = np.r_[True, np.diff(km) > 0]
    points = points[distinct]
    vectors = np.diff(points, axis=0)
    squared = np.sum(vectors**2, axis=1)
    tolerance = SHAPE_EQUAL_DISTANCE_M**2
    turnbacks = np.zeros(len(points), dtype=bool)
    for gap in (1, 2):
        before = np.arange(len(vectors) - gap)
        after = before + gap
        reverses = np.sum(vectors[before] * vectors[after], axis=1) < 0
        if gap == 2:
            reverses &= squared[before + 1] <= tolerance
        before, after = before[reverses], after[reverses]
        inbound_shorter = squared[before] <= squared[after]
        shorter = np.where(inbound_shorter, before, after)
        longer = np.where(inbound_shorter, after, before)
        # Both ends of the shorter edge must lie within tolerance of the longer edge.
        relative = points[shorter[:, None] + [0, 1]] - points[longer, None]
        direction = vectors[longer, None]
        fraction = np.clip(np.sum(relative * direction, axis=2) / squared[longer, None], 0, 1)
        offsets = relative - fraction[..., None] * direction
        retraces = np.all(np.sum(offsets**2, axis=2) <= tolerance, axis=1)
        turnbacks[before[retraces] + 1] = True
    return km[distinct][turnbacks]


def _consistent_shape_anchors(
    points: np.ndarray, km: np.ndarray, positions: np.ndarray, coordinates: np.ndarray,
    detours: np.ndarray,
) -> np.ndarray:
    """Check along-shape agreement after matching has checked the stop offsets."""
    published = np.isfinite(coordinates[:, 2])
    detours = detours & published[:-1] & published[1:]
    checked = np.flatnonzero(np.r_[detours, False] | np.r_[False, detours])
    consistent = np.zeros(len(positions), dtype=bool)
    if not len(checked):
        return consistent

    distinct = np.r_[True, np.diff(km) > 0]
    points, km = points[distinct], km[distinct]
    stops = coordinates[checked, :2]
    projections = _shape_projections(points, km, stops)
    tolerance = SHAPE_DISTANCE_OVERRUN_M / 1000
    for i, stop, (visits, _) in zip(checked, stops, projections, strict=True):
        position = positions[i]
        # Use the visit near the published position in the order the calls were matched.
        after_previous = i == 0 or visits > positions[i - 1]
        before_next = i == len(positions) - 1 or visits < positions[i + 1]
        consistent[i] = np.any(
            after_previous & before_next & (np.abs(visits - position) <= tolerance)
        )
        if not consistent[i] and i in (0, len(positions) - 1):
            # A trimmed terminus can project beyond the used path. Check the
            # along-track overrun on its incident segment before clipping to the end.
            is_start = i == 0
            side = "right" if is_start else "left"
            segment = np.clip(km.searchsorted(position, side=side) - 1, 0, len(km) - 2)
            vector = points[segment + 1] - points[segment]
            fraction = np.dot(stop - points[segment], vector) / np.dot(vector, vector)
            projected = km[segment] + fraction * (km[segment + 1] - km[segment])
            overrun = position - projected if is_start else projected - position
            consistent[i] = 0 <= overrun <= tolerance
    return consistent


def _schedule_seconds(departure: np.ndarray, arrival: np.ndarray) -> np.ndarray:
    """Scheduled seconds between a departure and a later arrival, read at minute precision.

    MobilityData StopTimeTravelSpeedValidator.getTimeBetweenStops: a non-positive gap
    counts as 60 s; when both times are whole minutes, either may have been rounded, so
    the gap gains 60 s. Missing times stay NaN (no speed test).
    """
    delta = arrival - departure
    with np.errstate(invalid="ignore"):
        minutes = (np.fmod(departure, 60) == 0) & (np.fmod(arrival, 60) == 0)
        return np.where(delta <= 0, 60.0, np.where(minutes, delta + 60, delta))


def _shape_too_fast(
    positions: np.ndarray, departure: np.ndarray, arrival: np.ndarray, speed: float,
) -> bool:
    """Apply MobilityData's consecutive and far-stop speed tests to measured shape km."""
    legs = np.diff(positions)
    with np.errstate(invalid="ignore"):
        if np.any(legs * 3600 > speed * _schedule_seconds(departure, arrival)):
            return True
        # Far stops: every run of consecutive legs covering more than 10 km of shape.
        start, end = np.triu_indices(len(legs), k=1)
        span = positions[end + 1] - positions[start]
        far = span > SHAPE_FAR_SPAN_KM
        start, end, span = start[far], end[far], span[far]
        elapsed = _schedule_seconds(departure[start], arrival[end])
        return bool(np.any(span * 3600 > speed * elapsed))


def _shape_leg_rejection(
    positions: np.ndarray, direct: np.ndarray, departure: np.ndarray, arrival: np.ndarray,
    speed: float, turnbacks: np.ndarray, anchored: np.ndarray,
) -> str | None:
    """departure[i] leaves call i and arrival[i] reaches call i + 1, both in seconds."""
    if _shape_too_fast(positions, departure, arrival, speed):
        return "shape_too_fast_for_schedule"
    legs = np.diff(positions)
    elapsed = arrival - departure
    confirmed = anchored[:-1] & anchored[1:] & np.isfinite(elapsed)
    if not np.any((legs > SHAPE_MAX_RATIO * direct) & ~confirmed):
        return None
    # Only a two-call trip can have one leg that represents its entire loop.
    if len(legs) != 1 or direct[0] * 1000 > SHAPE_STOP_OFFSET_M:
        return "shape_excessive_stop_detour"
    # A loop can share an entrance and exit stem. An immediate retrace within it
    # is a spur, even if the trip returns to its starting stop.
    start, end = sorted(abs(positions))
    if turnbacks.searchsorted(start, side="right") < turnbacks.searchsorted(end):
        return "shape_excessive_stop_detour"
    if not np.isfinite(elapsed[0]) and not anchored.all():
        return "unconfirmed_shape_detour"
    return None


def _shape_lengths(
    trips: pd.DataFrame, shapes: pd.DataFrame, calls: pd.DataFrame,
) -> None:
    shapes = shapes.sort_values("sequence")
    shape_indices = shapes.groupby("shape_id", sort=False).indices
    shape_latlon = shapes[["lat", "lon"]].to_numpy()
    shape_sequences = shapes["sequence"].to_numpy()
    shape_points = shapes[["x", "y"]].to_numpy()
    shape_distances = shapes["distance"].to_numpy()
    calls = calls.sort_values("sequence")
    trip_indices = calls.groupby("trip_id", sort=False).indices
    call_coordinates = calls[["x", "y", "distance"]].to_numpy()
    call_latlon = calls[["lat", "lon"]].to_numpy()
    call_sequences = calls["sequence"].to_numpy()
    arrival = calls["arrival"].to_numpy(dtype=float, na_value=np.nan)
    departure = calls["departure"].to_numpy(dtype=float, na_value=np.nan)
    lengths = trips["shape_km"].to_numpy(copy=True)
    reasons = trips["shape_rejection_reason"].to_numpy(copy=True)
    stop_lengths = trips["seq_length_km"].to_numpy()
    route_types = trips["route_type"].to_numpy()
    trip_ids = trips.index.to_numpy()
    valid_sequences = {}
    for shape_id, trip_rows in trips.groupby("shape_id", sort=False).indices.items():
        if shape_id == "":
            continue
        vertices = shape_indices.get(shape_id)
        if vertices is None:
            reasons[trip_rows] = "missing_shape"
            continue
        ll = shape_latlon[vertices]
        sequence = shape_sequences[vertices]
        if (
            len(ll) < 2 or not np.isfinite(ll).all()
            or not np.isfinite(sequence).all() or np.any(sequence < 0)
            or np.any(sequence != np.floor(sequence)) or np.any(np.diff(sequence) <= 0)
        ):
            reasons[trip_rows] = "invalid_shape_geometry"
            continue
        km = np.r_[0.0, np.cumsum(_haversine_km(*ll[:-1].T, *ll[1:].T))]
        if km[-1] <= 0:
            reasons[trip_rows] = "invalid_shape_geometry"
            continue
        points = shape_points[vertices]
        published = shape_distances[vertices]
        turnbacks = _shape_turnbacks(points, km)
        has_distances = np.isfinite(published[[0, -1]]).all() and published[-1] > published[0]
        patterns = {}
        for trip_row in trip_rows:
            indices = trip_indices[trip_ids[trip_row]]
            sequence = call_sequences[indices]
            coordinates = call_coordinates[indices]
            positions, reason = None, "invalid_stop_sequence"
            sequence_key = sequence.tobytes()
            if sequence_key not in valid_sequences:
                valid_sequences[sequence_key] = (
                    len(indices) >= 2 and np.isfinite(sequence).all()
                    and np.all(sequence >= 0) and np.all(sequence == np.floor(sequence))
                    and np.all(np.diff(sequence) > 0)
                )
            if valid_sequences[sequence_key]:
                stops = call_latlon[indices]
                key = coordinates.tobytes(), stops.tobytes()
                if key not in patterns:
                    positions, reason = _match_shape(points, km, published, coordinates)
                    direct, anchored = None, None
                    if positions is not None:
                        direct = _haversine_km(*stops[:-1].T, *stops[1:].T)
                        anchored = np.zeros(len(positions), dtype=bool)
                        if has_distances:
                            detours = np.diff(positions) > SHAPE_MAX_RATIO * direct
                            anchored = _consistent_shape_anchors(
                                points, km, positions, coordinates, detours,
                            )
                    patterns[key] = positions, reason, direct, anchored, {}
                positions, reason, direct, anchored, schedule_checks = patterns[key]
            length = np.nan
            if positions is not None:
                length = positions[-1] - positions[0]
                stop_km = stop_lengths[trip_row]
                if stop_km > 0 and length < SHAPE_MIN_RATIO * stop_km:
                    reason = "shape_shorter_than_stop_path"
                else:
                    leaves = departure[indices[:-1]]
                    reaches = arrival[indices[1:]]
                    route_type = route_types[trip_row]
                    # Trips with the same geometry can have different scheduled times. The
                    # check depends on times relative to one origin and on minute alignment.
                    times = np.r_[leaves, reaches]
                    known = times[np.isfinite(times)]
                    origin = known[0] if len(known) else 0.0
                    schedule_key = (
                        route_type, float(np.fmod(origin, 60)), (times - origin).tobytes(),
                    )
                    if schedule_key not in schedule_checks:
                        default_speed = 150 if route_type in BUS_ROUTE_TYPES else 200
                        speed = SHAPE_SPEED_KPH.get(route_type, default_speed)
                        schedule_checks[schedule_key] = _shape_leg_rejection(
                            positions, direct, leaves, reaches, speed, turnbacks, anchored,
                        )
                    reason = schedule_checks[schedule_key]
            lengths[trip_row] = np.nan if reason else length
            reasons[trip_row] = reason
    trips["shape_km"] = lengths
    trips["shape_rejection_reason"] = pd.array(reasons, dtype=trips["shape_rejection_reason"].dtype)
    trips["shape_rejected"] = trips["shape_rejection_reason"].notna()


def operator_key(name: str) -> str:
    """Operator identity across feeds: accent/case/punctuation-insensitive agency name."""
    return _norm(name)


# --------------------------------------------------------------------------- one feed


# FR-10t (DECISIONS 2026-12-12), after the NL U-flex rule: a trip is on demand when any row
# names a booking rule or a pickup/drop-off window, or when every row has pickup_type or
# drop_off_type 2 (phone the agency). Type 3 marks ordinary request stops and never counts.
_PHONE_COLUMNS = ("pickup_type", "drop_off_type")
_BOOKING_COLUMNS = (
    "pickup_booking_rule_id", "drop_off_booking_rule_id", "start_pickup_drop_off_window",
    "end_pickup_drop_off_window",
)
# Reason code published per excluded route in b4_route_frequency.on_demand_routes.
ON_DEMAND_CODE = "on_demand_service"
ON_DEMAND_REASON = (
    "On-demand (TAD) route: every trip runs only when booked (GTFS booking rule, pickup/drop-off "
    "window or phone-the-agency stops), so its published slots are not scheduled departures. "
    "Excluded from frequency and most-trips rankings, as Netherlands U-flex."
)


def _on_demand_partials(df: pd.DataFrame) -> pd.DataFrame:
    booked = pd.Series(False, index=df.index)
    for col in _BOOKING_COLUMNS:
        if col in df:
            booked |= df[col].fillna("").str.strip().ne("")
    phone = pd.Series(False, index=df.index)
    for col in _PHONE_COLUMNS:
        if col in df:
            phone |= df[col].fillna("").str.strip().eq("2")
    return pd.DataFrame({"trip_id": df["trip_id"], "booked": booked, "phone": phone}).groupby(
        "trip_id", observed=True,
    ).agg(booked=("booked", "any"), phone=("phone", "sum"), rows=("phone", "size"))


def _on_demand_trips(parts: list[pd.DataFrame]) -> set[str]:
    if not parts:
        return set()
    per_trip = pd.concat(parts).groupby(level=0).agg(
        booked=("booked", "any"), phone=("phone", "sum"), rows=("rows", "sum"),
    )
    flagged = per_trip["booked"] | per_trip["phone"].eq(per_trip["rows"])
    return set(per_trip.index[flagged].astype(str))


def _scan_feed(
    zip_path: Path, national_dates: Mapping[str, str | None], use_arrow: bool, mode: str = "all",
    repair: bool = False,
) -> dict:
    t0 = perf_counter()
    feed = zip_path.stem
    with ScheduleFeed(zip_path) as zf:
        if repair:
            zf.repair()
        names = {Path(n).name.lower(): n for n in zf.namelist()}
        # stops.txt is optional here: without it routes keep their stop counts but have no
        # coordinates (length null, no geography), they are not dropped.
        need = {"routes.txt", "trips.txt", "stop_times.txt"}
        if not need.issubset(names):
            return {"feed": feed, "status": "missing-" + "+".join(sorted(need - set(names)))}
        routes = _read_csv_ids(
            zf, names["routes.txt"],
            ["route_id", "route_type", "route_short_name", "route_long_name", "agency_id"],
        )
        routes["route_type"] = pd.to_numeric(routes.get("route_type"), errors="coerce")
        routes = routes[routes["route_type"].isin(route_types_for(mode))].drop_duplicates("route_id")
        agencies = pd.DataFrame(columns=["agency_id", "agency_name"])
        if "agency.txt" in names:
            agencies = _read_csv_ids(zf, names["agency.txt"], ["agency_id", "agency_name"])
        if "agency_name" not in agencies:
            agencies["agency_name"] = agencies.get("agency_id", "")
        if "agency_id" not in agencies:
            agencies["agency_id"] = ""
        if "agency_id" not in routes:
            routes["agency_id"] = ""
        if len(agencies) == 1:  # GTFS: agency_id may be omitted when there is one agency
            routes.loc[routes["agency_id"].eq(""), "agency_id"] = agencies["agency_id"].iloc[0]
        routes = routes.merge(agencies[["agency_id", "agency_name"]].drop_duplicates("agency_id"),
                              on="agency_id", how="left")
        for col in ("route_short_name", "route_long_name", "agency_name"):
            if col not in routes:
                routes[col] = ""
            routes[col] = routes[col].fillna("").map(_clean_name)

        trips = _read_csv_ids(zf, names["trips.txt"], ["trip_id", "route_id", "service_id", "shape_id"])
        trips = trips[trips["route_id"].isin(routes["route_id"])].drop_duplicates("trip_id")
        if "shape_id" not in trips:
            trips["shape_id"] = ""
        has_service = "service_id" in trips
        if not has_service:
            trips["service_id"] = ""
        with calendar_view(zf) as (cal, ignored):
            usable = {Path(n).name.lower() for n in cal.namelist()} & set(_CALENDAR_COLUMNS)
            # No calendar at all: the routes and stops exist, but no day can be chosen.
            undated = not usable or not has_service
            if undated:
                flags = pd.DataFrame(False, index=pd.Index(trips["trip_id"]), columns=list(DAY_TYPES))
                flags.attrs[REFERENCE_DATES] = {zip_path.name: dict.fromkeys(DAY_TYPES)}
                flags.attrs[REFERENCE_DATE_REASONS] = {zip_path.name: dict.fromkeys(DAY_TYPES, "no_calendar")}
                frequencies = {}
            else:
                flags = supply_trip_flags(
                    cal, trips[["trip_id", "route_id", "service_id"]],
                    reference_date_overrides(zip_path.name), national_dates,
                )
                frequencies = read_frequencies(cal)
        weights = trip_departure_counts(flags.index, frequencies)
        trips = trips.set_index("trip_id").join(flags[list(DAY_TYPES)]).join(weights.rename("weight"))
        trips[list(DAY_TYPES)] = trips[list(DAY_TYPES)].fillna(False).astype(bool)
        # Undated feed: trips stay (structure only); their departures per day are unknown, not 0.
        trips["undated"] = undated
        trips = trips[trips[list(DAY_TYPES)].any(axis=1) | undated]
        meta = {
            REFERENCE_DATES: flags.attrs.get(REFERENCE_DATES, {}),
            REFERENCE_DATE_REASONS: flags.attrs.get(REFERENCE_DATE_REASONS, {}),
            "calendar_tables_ignored": ignored,
        }
        if trips.empty:
            return {"feed": feed, "status": "no-active-trips", "meta": meta,
                    "routes": routes.iloc[0:0], "trips": pd.DataFrame(), "route_stops": pd.DataFrame()}

        stops = (
            _read_csv_ids(zf, names["stops.txt"], ["stop_id", "stop_lat", "stop_lon"])
            if "stops.txt" in names else pd.DataFrame()
        )
        for col in ("stop_id", "stop_lat", "stop_lon"):
            if col not in stops:
                stops[col] = ""
        stops = stops.drop_duplicates("stop_id").set_index("stop_id")
        slat, slon = _sane_coords(
            pd.to_numeric(stops["stop_lat"], errors="coerce").to_numpy(dtype=float),
            pd.to_numeric(stops["stop_lon"], errors="coerce").to_numpy(dtype=float),
        )
        slat, slon = pd.Series(slat, index=stops.index), pd.Series(slon, index=stops.index)
        trip_route = trips["route_id"]

        shape_trips = trips.index[trips["shape_id"].ne("")]
        shape_calls: list[pd.DataFrame] = []
        parts: list[pd.DataFrame] = []
        pairs: list[pd.DataFrame] = []
        weekday_pairs: list[pd.DataFrame] = []
        weekday_trips = trips.index[trips["weekday"]] if mode == "bus" else pd.Index([])
        active = set(trips.index)
        row_offset = 0
        demand_parts: list[pd.DataFrame] = []
        for df in _iter_frames(
            zf, names["stop_times.txt"],
            ["trip_id", "stop_id", "stop_sequence", "departure_time", "arrival_time",
             "shape_dist_traveled", *_PHONE_COLUMNS, *_BOOKING_COLUMNS],
            keep_trips=active, use_arrow=use_arrow,
        ):
            demand_parts.append(_on_demand_partials(df))
            if "stop_id" not in df:
                # GTFS-Flex / demand-responsive zones (location_id instead of stop_id): no fixed stops to map.
                return {"feed": feed, "status": "no-fixed-stops", "meta": meta,
                        "routes": routes.iloc[0:0], "trips": pd.DataFrame(), "route_stops": pd.DataFrame()}
            if "stop_sequence" in df:
                seq = pd.to_numeric(df["stop_sequence"], errors="coerce").to_numpy(dtype=float)
            else:
                # stop_sequence is required by GTFS but some publishers omit it: file order is the order.
                seq = np.arange(row_offset, row_offset + len(df), dtype=float)
            row_offset += len(df)
            lat = df["stop_id"].map(slat).to_numpy(dtype=float)
            lon = df["stop_id"].map(slon).to_numpy(dtype=float)
            if len(shape_trips):
                shaped = df["trip_id"].isin(shape_trips).to_numpy()
                if shaped.any():
                    selected = df.loc[shaped]
                    missing = pd.Series("", index=selected.index)
                    departure = selected.get("departure_time", missing)
                    arrival = selected.get("arrival_time", missing)
                    shape_calls.append(pd.DataFrame({
                        "trip_id": selected["trip_id"], "sequence": seq[shaped],
                        "lat": lat[shaped], "lon": lon[shaped],
                        "distance": _published_shape_distance(selected),
                        "arrival": _gtfs_seconds(arrival.where(arrival.ne(""), departure)),
                        "departure": _gtfs_seconds(departure.where(departure.ne(""), arrival)),
                    }))
            valid_sequence = np.isfinite(seq)
            df = df[valid_sequence]
            if df.empty:
                continue
            lat, lon = lat[valid_sequence], lon[valid_sequence]
            dep = df["departure_time"] if "departure_time" in df else df.get(
                "arrival_time", pd.Series("", index=df.index),
            )
            parts.append(_partials(
                df["trip_id"], seq[valid_sequence], lat, lon,
                {"stop_id": df["stop_id"], "dep": dep.where(dep.ne(""), df.get("arrival_time", dep))},
            ))
            pr = pd.DataFrame({"route_id": df["trip_id"].map(trip_route).to_numpy(), "stop_id": df["stop_id"].to_numpy()})
            pairs.append(pr.drop_duplicates())
            if len(weekday_trips):
                weekday_pairs.append(
                    df.loc[df["trip_id"].isin(weekday_trips), ["trip_id", "stop_id"]]
                    .drop_duplicates().astype("category")
                )
        tt = _combine_partials(parts)
        on_demand = _on_demand_trips(demand_parts)
        if tt.empty:
            return {"feed": feed, "status": "no-stop-times", "meta": meta,
                    "routes": routes.iloc[0:0], "trips": pd.DataFrame(), "route_stops": pd.DataFrame()}
        tt = tt.rename(columns={"key": "trip_id", "n": "n_stops", "length_km": "seq_length_km"})
        tt["first_dep_min"] = departure_minutes(tt["first_dep"].astype(str)).to_numpy()
        # Time at the last stop: with n_stops it tells two services that share a terminus and a first
        # departure apart (express vs local) in the cross-feed dedup fingerprint.
        tt["last_dep_min"] = departure_minutes(tt["last_dep"].astype(str)).to_numpy()
        trips = trips.join(tt.set_index("trip_id")[
            ["n_stops", "seq_length_km", "first_lat", "first_lon", "last_lat", "last_lon", "first_dep_min",
             "last_dep_min"]
        ]).dropna(subset=["n_stops"])
        trips["on_demand"] = trips.index.isin(on_demand)
        trips["shape_km"] = np.nan
        trips["shape_rejected"] = False
        trips["shape_rejection_reason"] = pd.Series(pd.NA, index=trips.index, dtype="string")

        rs = pd.concat(pairs, ignore_index=True).drop_duplicates()
        rs["lat"] = rs["stop_id"].map(slat).to_numpy(dtype=float)
        rs["lon"] = rs["stop_id"].map(slon).to_numpy(dtype=float)

        if shape_calls:
            shape_ids = set(trips.loc[trips["shape_id"].ne(""), "shape_id"])
            sparts = []
            if "shapes.txt" in names:
                for df in _iter_frames(
                    zf, names["shapes.txt"],
                    ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence",
                     "shape_dist_traveled"],
                    use_arrow=use_arrow,
                ):
                    df = df[df["shape_id"].isin(shape_ids)]
                    if df.empty:
                        continue
                    plat, plon = _sane_coords(
                        pd.to_numeric(df.get("shape_pt_lat", ""), errors="coerce"),
                        pd.to_numeric(df.get("shape_pt_lon", ""), errors="coerce"),
                    )
                    sparts.append(pd.DataFrame({
                        "shape_id": df["shape_id"], "lat": plat, "lon": plon,
                        "sequence": pd.to_numeric(df.get("shape_pt_sequence", ""), errors="coerce"),
                        "distance": _published_shape_distance(df),
                    }))
            shapes = pd.concat(sparts, ignore_index=True) if sparts else pd.DataFrame(
                columns=["shape_id", "lat", "lon", "sequence", "distance"],
            )
            calls = pd.concat(shape_calls, ignore_index=True)
            for frame in (shapes, calls):
                frame[["x", "y"]] = _l93_xy(
                    frame["lat"].to_numpy(float), frame["lon"].to_numpy(float),
                )
            trips["route_type"] = trips["route_id"].map(routes.set_index("route_id")["route_type"])
            _shape_lengths(trips, shapes, calls)
            trips = trips.drop(columns="route_type")

    weekday_stops = pd.DataFrame()
    if mode == "bus":
        weekday_stops = (
            pd.concat(weekday_pairs, ignore_index=True).drop_duplicates().astype("category")
            if weekday_pairs else pd.DataFrame(columns=["trip_id", "stop_id"])
        )

    trips = trips.reset_index().rename(columns={"index": "trip_id"})
    trips.insert(0, "feed", feed)
    routes.insert(0, "feed", feed)
    rs.insert(0, "feed", feed)
    return {
        "feed": feed, "status": "ok", "meta": meta, "routes": routes, "trips": trips,
        "route_stops": rs, "weekday_stops": weekday_stops, "seconds": round(perf_counter() - t0, 1),
    }


def _cache_path(
    cache_dir: Path, zip_path: Path, national_dates: Mapping[str, str | None], mode: str = "all",
    repair: bool = False,
) -> Path:
    token = json.dumps(
        [
            SCAN_VERSION,
            nap_cache_version(),
            mode,
            zip_path.name,
            feed_sha256(zip_path),
            dict(national_dates),
            reference_date_overrides(zip_path.name),
            repair,
        ],
        sort_keys=True,
    )
    return cache_dir / "scan" / hashlib.sha256(token.encode()).hexdigest()


NAP_CACHE_TOMBSTONE_PREFIX = ".evicted-"
_SCAN_FRAMES = ("routes", "trips", "route_stops", "weekday_stops")


def remove_nap_cache_entry(path: Path) -> None:
    """Move an entry out of the lookup namespace before deleting its contents."""
    if not path.name.startswith(NAP_CACHE_TOMBSTONE_PREFIX):
        tombstone = path.with_name(f"{NAP_CACHE_TOMBSTONE_PREFIX}{uuid4().hex}")
        try:
            path.rename(tombstone)
        except FileNotFoundError:
            return
        path = tombstone
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("NAP cache tombstone {} not removed: {}", path, exc)


def publish_nap_cache_entry(staged: Path, path: Path) -> None:
    """Publish a complete generation and replace any incomplete directory at its key."""
    try:
        staged.rename(path)
    except OSError:
        if not path.is_dir():
            raise
        if all((path / member.name).is_file() for member in staged.iterdir()):
            return
        remove_nap_cache_entry(path)
        staged.rename(path)


def scan_feed(
    zip_path: Path, national_dates: Mapping[str, str | None], cache_dir: Path | None, mode: str = "all",
    repair: bool = False,
) -> dict:
    """Scan one GTFS zip into compact route / trip / route-stop frames (disk-cached, per mode set)."""
    folder = _cache_path(cache_dir, zip_path, national_dates, mode, repair) if cache_dir else None
    if folder is not None:
        try:
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
            frames = {name: pd.read_parquet(folder / f"{name}.parquet") for name in _SCAN_FRAMES}
        except FileNotFoundError:
            pass
        else:
            mark_cache_used(folder)
            return {"feed": zip_path.stem, **meta, **frames, "cached": True}
    try:
        out = _scan_feed(zip_path, national_dates, True, mode, repair)
    except Exception as exc:  # noqa: BLE001 - retry once on the slower, more tolerant reader
        logger.warning("scan {} arrow failed ({}); retrying with pandas", zip_path.name, exc)
        try:
            out = _scan_feed(zip_path, national_dates, False, mode, repair)
        except Exception as exc2:  # noqa: BLE001
            logger.warning("scan {} failed: {}", zip_path.name, exc2)
            return {"feed": zip_path.stem, "status": f"error:{type(exc2).__name__}"}
    if folder is not None and out["status"] in {"ok", "no-active-trips", "no-stop-times", "no-fixed-stops"}:
        folder.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=folder.parent) as temporary:
            staged = Path(temporary)
            for name in _SCAN_FRAMES:
                out.get(name, pd.DataFrame()).to_parquet(staged / f"{name}.parquet", index=False)
            (staged / "meta.json").write_text(
                json.dumps({"status": out["status"], "meta": out.get("meta", {})}),
                encoding="utf-8",
            )
            publish_nap_cache_entry(staged, folder)
    return out


def _scan_job(args: tuple) -> dict:
    return scan_feed(*args)


def scan_network(
    zips: Sequence[Path], national_dates: Mapping[str, str | None], cache_dir: Path | None,
    *, workers: int = 1, mode: str = "all", repaired_feeds: Collection[str] = (),
) -> dict[str, dict]:
    """Scan every feed (parallel across feeds when ``workers`` > 1)."""
    jobs = [(z, dict(national_dates), cache_dir, mode, z.name in repaired_feeds) for z in zips]
    if workers > 1 and len(jobs) > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_scan_job, jobs, chunksize=1))
    else:
        results = [_scan_job(j) for j in jobs]
    return {r["feed"]: r for r in results}


def scan_bus_supply(
    selection: FeedSelection, cache_dir: Path, workers: int,
) -> tuple[dict[str, dict], dict[str, str | None]]:
    """Read the bus-mode scan, including its own weekend reference dates."""
    national = supply_reference_dates(selection, cache_dir=cache_dir, workers=workers, mode="bus")
    scans = scan_network(
        selection.paths, national, cache_dir,
        workers=workers, mode="bus", repaired_feeds=selection.repaired_feeds,
    )
    return scans, national


# --------------------------------------------------------------------------- assembly


@dataclass
class NetworkTables:
    route_geometries: pd.DataFrame
    route_trip_frequency: pd.DataFrame
    route_urban_rural: pd.DataFrame
    extras: dict


def _classify_shares(urban: np.ndarray, rural: np.ndarray, known: np.ndarray) -> np.ndarray:
    """England ``_classify_route`` on shares of classified stops; unknown if none classified."""
    with np.errstate(invalid="ignore", divide="ignore"):
        u, r = urban / known, rural / known
    cls = np.where(u > URBAN_SHARE_THRESHOLD, "urban", np.where(r > URBAN_SHARE_THRESHOLD, "rural", "mixed"))
    return np.where(known > 0, cls, None)


def hhi_from_counts(counts: pd.Series) -> float:
    """HHI on 0–10,000 (sum of squared percentage shares); never mixed with a 0–1 Herfindahl."""
    total = float(counts.sum())
    return float(((counts / total * 100.0) ** 2).sum()) if total > 0 else float("nan")


def _hhi_block(routes: pd.DataFrame) -> dict | None:
    if routes.empty:
        return None
    counts = routes.groupby("operator_key").size().sort_values(ascending=False)
    names = routes.groupby("operator_key")["agency_name"].agg(lambda s: s.value_counts().index[0])
    total = int(counts.sum())
    return {
        "hhi": hhi_from_counts(counts),
        "n_routes": total,
        "n_operators": int(len(counts)),
        "top_operator": str(names[counts.index[0]]),
        "top_operator_share": float(counts.iloc[0]) / total * 100,
    }


def _probe(ok: list[dict]) -> pd.DataFrame:
    """Empty frame carrying the per-feed reference dates of the scanned feeds (for provenance helpers)."""
    frame = pd.DataFrame()
    dates: dict[str, dict] = {}
    for s in ok:
        dates.update(s["meta"].get(REFERENCE_DATES, {}))
    frame.attrs[REFERENCE_DATES] = dates
    return frame


def _primary_regions(placed: pd.DataFrame, route_keys: list[str]) -> tuple[pd.Series, pd.Series]:
    counts = (
        placed.groupby([*route_keys, "region"], observed=True)
        .size().rename("stop_count").reset_index()
    )
    region_codes = {slug: code for code, slug in REGION_SLUG_BY_CODE.items()}
    counts["region_code"] = counts["region"].map(region_codes)
    primary = counts.sort_values(
        ["stop_count", "region_code", "region"], ascending=[False, True, True],
    ).drop_duplicates(route_keys)
    return primary.set_index(route_keys)["region"], counts.groupby(route_keys).size()


def _weekday_route_metrics(
    trips: pd.DataFrame, scans: list[dict], placed: pd.DataFrame,
) -> pd.DataFrame:
    """Measure bus geometry on surviving weekday trips for comparison with raw worksheets."""
    route_keys = ["feed", "route_id"]
    lengths = trips.groupby(route_keys).agg(
        shape=("shape_km", "max"), stops=("seq_length_km", "max"),
    )
    length = lengths["shape"].where(lengths["shape"].gt(0), lengths["stops"])
    metrics = length.where(length.gt(0)).rename("weekday_length_km").to_frame()
    owners = {
        feed: group.set_index("trip_id")["route_id"] for feed, group in trips.groupby("feed")
    }
    pairs = []
    for scan in scans:
        feed = scan["feed"]
        stops = scan.get("weekday_stops")
        if feed not in owners or stops is None or stops.empty:
            continue
        routes = stops["trip_id"].map(owners[feed])
        fixed = routes.notna() & stops["stop_id"].str.strip().ne("")
        pairs.append(
            stops.loc[fixed, ["stop_id"]].assign(feed=feed, route_id=routes[fixed])
            .drop_duplicates()
        )
    if pairs:
        weekday_pairs = pd.concat(pairs, ignore_index=True)
        counts = weekday_pairs.groupby(route_keys, observed=True).size()
        weekday_placed = placed.merge(weekday_pairs, on=[*route_keys, "stop_id"])
        aoms = weekday_placed.groupby(route_keys, observed=True)["aom_id"].nunique()
        metrics["weekday_cross_aom"] = aoms.gt(1).where(aoms.gt(0)).reindex(metrics.index)
        metrics["weekday_stop_count"] = counts.reindex(metrics.index, fill_value=0)
    else:
        metrics["weekday_cross_aom"] = None
        metrics["weekday_stop_count"] = 0
    return metrics.reset_index()


def build_route_tables(
    scans: Mapping[str, dict], geo: FrGeography | None, *, mode: str = "all",
    national: Mapping[str, str | None] | None = None,
    bus_supply: tuple[Mapping[str, dict], Mapping[str, str | None]] | None = None,
) -> NetworkTables:
    """Assemble route tables from per-feed scans: dedup, geography, classification, HHI."""
    t0 = perf_counter()
    ok = [s for s in scans.values() if s.get("status") == "ok" and len(s.get("trips", ()))]
    weekday_bus = None
    if bus_supply is not None:
        bus_scans, bus_dates = bus_supply
        bus_flagged, _ = deduplicate_scans(bus_scans, bus_dates, days=("weekday",))
        weekday_bus = weekday_bus_rows(bus_flagged)
        del bus_flagged
    has_bus_weekday = weekday_bus is not None and not weekday_bus.empty
    if not ok and not has_bus_weekday:
        return NetworkTables(*(pd.DataFrame() for _ in range(3)), extras={"n_routes": 0, "mode": mode})
    with_dups, dedup_report = deduplicate_scans(scans, national, weekday_bus=weekday_bus)

    route_keys = ["feed", "route_id"]
    route_frames = [s["routes"] for s in ok]
    pair_frames = [s["route_stops"] for s in ok]
    if has_bus_weekday:
        bus_ok = [s for s in bus_scans.values() if s.get("status") == "ok"]
        weekday_keys = weekday_bus.loc[~weekday_bus["dup_weekday"], route_keys].drop_duplicates()
        bus_routes = pd.concat([s["routes"] for s in bus_ok], ignore_index=True)
        bus_pairs = pd.concat([s["route_stops"] for s in bus_ok], ignore_index=True)
        route_frames.append(bus_routes.merge(weekday_keys, on=route_keys))
        pair_frames.append(bus_pairs.merge(weekday_keys, on=route_keys).assign(bus_weekday=True))
    routes = pd.concat(route_frames, ignore_index=True)
    pairs = pd.concat(pair_frames, ignore_index=True)
    if has_bus_weekday:
        routes = routes.drop_duplicates(route_keys, keep="last")
        pairs = pairs.drop_duplicates([*route_keys, "stop_id"], keep="last")
    # Departures per day are NULL (not 0) where the date is unknown: a feed with no calendar,
    # or a day type no feed has a reference date for.
    undated = with_dups["undated"].fillna(False).astype(bool) if "undated" in with_dups else pd.Series(
        False, index=with_dups.index)
    no_date = unavailable_day_types(_probe(ok))
    if has_bus_weekday:
        no_date.discard("weekday")
    for d in DAY_TYPES:
        counted = np.where(with_dups[d] & ~with_dups[f"dup_{d}"], with_dups["weight"], 0).astype(float)
        counted[(undated | (d in no_date)).to_numpy()] = np.nan
        with_dups[f"n_{d}"] = counted
    with_dups["alive"] = (with_dups[[f"n_{d}" for d in DAY_TYPES]].sum(axis=1) > 0) | undated

    allowed = BUS_ROUTE_TYPES if mode == "bus" else _PT
    tt = with_dups.loc[with_dups["alive"] & with_dups["route_type"].isin(allowed)]
    if has_bus_weekday:
        tt = tt.assign(rejected_trip=tt["trip_id"].where(tt["shape_rejected"]))
    # A route is on demand when every reference weekday trip is (FR-10t), counted before
    # cross-feed de-dup as the verifier does: duplicate trips leave `tt` (not alive) but
    # still count here. Weekends do not count.
    od_rows = with_dups.loc[
        with_dups["route_type"].isin(allowed) & with_dups["weekday"].fillna(False).astype(bool)
    ]
    trip_on_demand = (
        od_rows["on_demand"].fillna(False).astype(bool) if "on_demand" in od_rows
        else pd.Series(False, index=od_rows.index)
    )
    od_routes = (
        od_rows.assign(od=trip_on_demand)
        .groupby(route_keys)["od"].agg(lambda s: bool(len(s)) and bool(s.all()))
        .rename("on_demand").reset_index()
    )
    grp = tt.groupby(route_keys)

    def _total(s: pd.Series) -> float:
        return s.sum(min_count=1)

    agg = grp.agg(
        n_trips_per_day=("n_weekday", _total), n_trips_saturday=("n_saturday", _total),
        n_trips_sunday=("n_sunday", _total),
        n_active_trips=("trip_id", "nunique" if has_bus_weekday else "size"),
        n_shapes=("shape_id", lambda s: int(s[s.ne("")].nunique())),
        shape_km=("shape_km", "max"), seq_km=("seq_length_km", "max"),
        n_shape_trips_rejected=(
            ("rejected_trip", "nunique") if has_bus_weekday else ("shape_rejected", "sum")
        ),
    ).reset_index()
    agg = agg.merge(od_routes, on=route_keys, how="left")
    agg["on_demand"] = agg["on_demand"].fillna(False).astype(bool)
    pair_counts = pairs.merge(agg[["feed", "route_id"]], on=["feed", "route_id"])
    # Cached route-stop pairs can include GTFS-Flex locations with a blank fixed-stop ID.
    fixed_stop = pair_counts["stop_id"].str.strip().fillna("").ne("")
    stop_count = (
        fixed_stop.groupby([pair_counts["feed"], pair_counts["route_id"]]).sum()
        .rename("stop_count").reset_index()
    )
    out = agg.merge(stop_count, on=["feed", "route_id"], how="left").merge(
        routes[["feed", "route_id", "route_short_name", "route_long_name", "route_type", "agency_id", "agency_name"]],
        on=["feed", "route_id"], how="left",
    )
    use_shape = out["shape_km"].gt(0)
    out["length_km"] = np.where(use_shape, out["shape_km"], out["seq_km"])
    out.loc[~out["length_km"].gt(0), "length_km"] = np.nan  # no usable geometry: null, never 0
    out["length_source"] = np.where(use_shape, "shapes", np.where(out["length_km"].notna(), "stop_sequence", None))
    out["has_geometry"] = out["length_km"].notna()
    out["agency_name"] = out["agency_name"].where(out["agency_name"].ne(""), out["agency_id"])
    out["agency_name"] = out["agency_name"].where(out["agency_name"].ne(""), "unknown (" + out["feed"] + ")")
    out["operator_key"] = out["agency_name"].map(operator_key)
    out["route_key"] = out["feed"] + ":" + out["route_id"]
    out["route_short_name"] = out["route_short_name"].where(out["route_short_name"].ne(""), out["route_long_name"])

    outside_bus_service = 0
    if geo is not None:
        placed = pair_counts.dropna(subset=["lat", "lon"]).copy()
        placed = placed.join(geo.assign(placed["lat"].to_numpy(), placed["lon"].to_numpy()).set_axis(placed.index))
        if mode == "bus" and all(
            "weekday_stops" in scan and "trip_id" in scan["weekday_stops"] for scan in ok
        ):
            weekday_metrics = _weekday_route_metrics(tt.loc[tt["n_weekday"].gt(0)], ok, placed)
            out = out.merge(weekday_metrics, on=route_keys, how="left")
        urban = placed["density_level"].le(URBAN_DENSITY_MAX)
        known = placed["density_level"].notna()
        placed["u"], placed["r"], placed["k"] = (urban & known).astype(int), (~urban & known).astype(int), known.astype(int)
        g = placed.groupby(["feed", "route_id"])
        geo_agg = g.agg(
            u=("u", "sum"), r=("r", "sum"), k=("k", "sum"), n_placed=("com", "count"),
            n_aoms=("aom_id", "nunique"), n_aom_known=("aom_id", "count"),
            n_communes=("com", "nunique"),
        )
        geo_agg["primary_region_slug"], geo_agg["n_regions"] = _primary_regions(placed, route_keys)
        geo_agg["urban_rural_classification"] = _classify_shares(
            geo_agg["u"].to_numpy(float), geo_agg["r"].to_numpy(float), geo_agg["k"].to_numpy(float))
        geo_agg["n_aoms"] = geo_agg["n_aoms"].where(geo_agg["n_aom_known"] > 0)
        out = out.merge(geo_agg.reset_index().drop(columns=["u", "r", "k", "n_aom_known"]),
                        on=["feed", "route_id"], how="left")
        out["cross_aom"] = (out["n_aoms"] > 1).where(out["n_aoms"].notna())
        out["primary_region"] = out["primary_region_slug"].map(REGION_NAME_BY_SLUG)
        if has_bus_weekday:
            # Apply bus-mode geographic scope and region to weekday bus departures.
            bus_placed = placed.loc[placed["bus_weekday"].eq(True)]
            bus_regions, _ = _primary_regions(bus_placed, route_keys)
            bus_in_scope = pd.MultiIndex.from_frame(
                bus_placed.loc[bus_placed["com"].notna(), route_keys],
            )
            out_keys = pd.MultiIndex.from_frame(out[route_keys])
            bus_weekday = out["route_type"].isin(BUS_ROUTE_TYPES) & out["n_trips_per_day"].gt(0)
            bus_outside = bus_weekday & ~out_keys.isin(bus_in_scope)
            outside_bus_service = int(out.loc[bus_outside, "n_trips_per_day"].sum())
            out.loc[bus_outside, "n_trips_per_day"] = 0
            in_scope = bus_weekday & ~bus_outside
            out.loc[in_scope, "primary_region_slug"] = bus_regions.reindex(out_keys[in_scope]).array
            out.loc[in_scope, "primary_region"] = out.loc[
                in_scope, "primary_region_slug"
            ].map(REGION_NAME_BY_SLUG)
            # A route may still have mixed-mode weekend service in France.
            has_weekend = out[["n_trips_saturday", "n_trips_sunday"]].gt(0).any(axis=1)
    else:
        for c in ("n_aoms", "cross_aom", "primary_region", "urban_rural_classification", "primary_region_slug"):
            out[c] = np.nan
    out["cross_la"] = out["cross_aom"]  # alias so England's builders read it unchanged
    scope = {"routes": 0, "weekday_trips": 0}
    if geo is not None:
        # France only: a route with no stop in metropolitan France (an Amsterdam–Munich coach,
        # a Madrid–Barcelona AVE) is not part of the French network.
        outside = out["n_placed"].fillna(0).eq(0)
        if has_bus_weekday:
            outside |= bus_outside & ~has_weekend
        scope = {
            "routes": int(outside.sum()),
            "weekday_trips": int(out.loc[outside, "n_trips_per_day"].sum()) + outside_bus_service,
        }
        out = out[~outside]
    out = out.sort_values(["feed", "route_id"]).reset_index(drop=True)

    weekday_columns = [
        column for column in ("weekday_length_km", "weekday_stop_count", "weekday_cross_aom")
        if column in out
    ]
    route_geometries = out.assign(route_id=out["route_key"])[[
        "route_id", "feed", "route_short_name", "route_long_name", "route_type", "agency_id",
        "agency_name", "operator_key", "primary_region", "primary_region_slug", "length_km",
        "length_source", "stop_count", "n_shapes", "n_shape_trips_rejected", "n_aoms", "cross_aom",
        "cross_la", "n_communes",
        "n_regions", "n_placed", "has_geometry", "n_active_trips", "n_trips_per_day", "n_trips_saturday",
        "n_trips_sunday", "urban_rural_classification", "on_demand", *weekday_columns,
    ]] if geo is not None else out.assign(route_id=out["route_key"])
    on_demand = out["on_demand"].fillna(False).astype(bool) if "on_demand" in out else (
        pd.Series(False, index=out.index)
    )
    weekday = out[(out["n_trips_per_day"] > 0) & ~on_demand]
    route_trip_frequency = weekday.assign(route_id=weekday["route_key"])[
        ["route_id", "n_trips_per_day", "route_short_name", "agency_name", "primary_region"]
    ].reset_index(drop=True)
    classified = out.dropna(subset=["urban_rural_classification"])
    route_urban_rural = classified.assign(route_id=classified["route_key"])[
        ["route_id", "urban_rural_classification", "primary_region"]
    ].reset_index(drop=True)

    extras = _extras(route_geometries, route_trip_frequency, route_urban_rural, dedup_report, ok, scans, mode)
    extras["out_of_scope"] = scope
    demand = out.loc[on_demand]
    extras["on_demand_routes"] = {
        "n_routes": int(len(demand)),
        "weekday_trips": int(demand["n_trips_per_day"].fillna(0).sum()),
        "route_ids": sorted(demand["route_key"].astype(str)),
        "reason": ON_DEMAND_REASON,
    }
    extras["seconds_assemble"] = round(perf_counter() - t0, 1)
    return NetworkTables(route_geometries, route_trip_frequency, route_urban_rural, extras)


def _total_or_none(col: pd.Series) -> int | None:
    return int(col.sum()) if col.notna().any() else None


def _extras(
    rg: pd.DataFrame, rtf: pd.DataFrame, rur: pd.DataFrame, dedup_report: dict,
    ok: list[dict], scans: Mapping[str, dict], mode: str,
) -> dict:
    """Section payload: keeps the keys ``sections.py`` already reads, adds the England-depth ones."""
    counts = rg.groupby("operator_key").size().sort_values(ascending=False)
    names = rg.groupby("operator_key")["agency_name"].agg(lambda s: s.value_counts().index[0])
    total = int(counts.sum())
    agencies = [
        {"name": str(names[k]), "agency_id": str(k), "n_routes": int(n), "share": float(n / total)}
        for k, n in counts.items()
    ]
    by_region = []
    for region, sub in rg.dropna(subset=["primary_region"]).groupby("primary_region"):
        block = _hhi_block(sub)
        if block:
            by_region.append({"region": region, **block})
    by_region.sort(key=lambda r: -r["n_routes"])
    reasons: dict[str, int] = {}
    ref_dates: dict[str, dict] = {}
    for s in ok:
        ref_dates.update(s["meta"].get(REFERENCE_DATES, {}))
        for per_feed in s["meta"].get(REFERENCE_DATE_REASONS, {}).values():
            for r in per_feed.values():
                reasons[r] = reasons.get(r, 0) + 1
    cls = rur["urban_rural_classification"].value_counts()
    n_cls = int(cls.sum())
    cross = rg[rg["cross_aom"].eq(True)]
    known_cross = rg["cross_aom"].notna()
    lengths = rg["length_km"].dropna()
    ur_counts = {k: int(cls.get(k, 0)) for k in ("urban", "rural", "mixed")}
    return {
        "mode": mode,
        "hhi": hhi_from_counts(counts) if total else None,
        "n_agencies": int(len(counts)),
        "n_routes": total,
        "agencies": agencies,
        "stops_per_route": rg["stop_count"].dropna().astype(int).tolist(),
        "route_length_km": lengths.round(3).tolist() or None,
        "mean_stops_per_route": float(rg["stop_count"].mean()) if total else None,
        "n_feeds": len(ok),
        "n_feeds_scanned": len(scans),
        "feeds_failed": {f: s["status"] for f, s in scans.items() if s.get("status") not in {"ok"}},
        "hhi_by_region": by_region,
        "urban_rural_routes": {
            **ur_counts, "n_unclassified": int(len(rg) - n_cls),
            "pct_urban": round(ur_counts["urban"] / n_cls * 100, 1) if n_cls else None,
            "pct_rural": round(ur_counts["rural"] / n_cls * 100, 1) if n_cls else None,
            "pct_mixed": round(ur_counts["mixed"] / n_cls * 100, 1) if n_cls else None,
        },
        "n_cross_aom": int(len(cross)),
        "pct_cross_aom": round(len(cross) / int(known_cross.sum()) * 100, 1) if known_cross.any() else None,
        "n_routes_aom_known": int(known_cross.sum()),
        "length_sources": rg["length_source"].value_counts().to_dict(),
        "n_routes_no_length": int(rg["length_km"].isna().sum()),
        "n_routes_shape_rejected": int(rg["n_shape_trips_rejected"].gt(0).sum())
        if "n_shape_trips_rejected" in rg else None,
        "top_routes": _route_records(rtf.sort_values(["n_trips_per_day", "route_id"], ascending=[False, True]).head(TOP_N)),
        "bottom_routes": _route_records(
            rtf.sort_values(["n_trips_per_day", "route_id"], ascending=[False, True]).iloc[TOP_N:]
            .tail(TOP_N).sort_values(["n_trips_per_day", "route_id"])),
        # None = no reference date / no calendar for that day type (unknown), never 0.
        "trips_per_day_national": _total_or_none(rg["n_trips_per_day"]),
        "trips_per_day_saturday": _total_or_none(rg["n_trips_saturday"]),
        "trips_per_day_sunday": _total_or_none(rg["n_trips_sunday"]),
        "n_routes_undated": int(rg["n_trips_per_day"].isna().sum()),
        "dedup": dedup_report,
        REFERENCE_DATES: ref_dates,
        REFERENCE_DATE_REASONS: reasons,
    }


def with_on_demand_routes(b4: dict, records: list[dict]) -> dict:
    """b4 with the on-demand list; a scope with no ranked route stays unavailable, list kept."""
    if not b4:
        return {"insufficient_data": True, "on_demand_routes": records}
    return {**b4, "on_demand_routes": records}


def _on_demand_records(
    rg: pd.DataFrame, rur: pd.DataFrame, region: str, region_name: str, urban_rural: str,
) -> list[dict]:
    """On-demand routes left out of the b4 ranking in this scope (FR-10t), by route id."""
    if "on_demand" not in rg:
        return []
    routes = rg[rg["on_demand"].fillna(False).astype(bool) & rg["n_trips_per_day"].fillna(0).gt(0)]
    routes = routes.dropna(subset=["primary_region"])
    if region != "all":
        routes = routes[routes["primary_region"] == region_name]
    if urban_rural != "all":
        kept = rur.loc[rur["urban_rural_classification"] == urban_rural, "route_id"]
        routes = routes[routes["route_id"].isin(kept)]
    return [
        {"route_id": str(r.route_id), "route_short_name": str(r.route_short_name),
         "reason": ON_DEMAND_CODE}
        for r in routes.sort_values("route_id").itertuples()
    ]


def _route_records(frame: pd.DataFrame) -> list[dict]:
    """England ``_route_record`` shape."""
    return [
        {
            "route_short_name": str(r.route_short_name), "agency_name": str(r.agency_name),
            "n_trips_per_day": int(r.n_trips_per_day), "primary_region": str(r.primary_region),
        }
        for r in frame.itertuples(index=False)
    ]


# --------------------------------------------------------------------------- section stats


def topology_stats(rg: pd.DataFrame, region: str = "all", region_name: str = "France") -> dict:
    """c7 stats in England's ``_build_network_topology`` shape, cross-AOM instead of cross-LA."""
    if rg.empty or "cross_aom" not in rg:
        return {}
    df = rg[rg["cross_aom"].notna()]
    if region != "all":
        df = df[df["primary_region"] == region_name]
    if df.empty:
        return {}
    cross = df[df["cross_aom"].astype(bool)]
    stats: dict = {
        "n_cross_aom": int(len(cross)),
        "pct_cross_aom": len(cross) / len(df) * 100,
    }
    lengths = df["length_km"].dropna()
    if not lengths.empty:
        stats["mean_length"] = float(lengths.mean())
        stats["median_length"] = float(lengths.median())
    if region == "all":
        stats["cross_aom_by_region"] = {}
        if not cross.empty:
            by_region = cross.groupby("primary_region").size()
            if not by_region.empty:
                densest = by_region.idxmax()
                stats["densest_corridor"] = str(densest)
                stats["densest_count"] = int(by_region[densest])
                stats["cross_aom_by_region"] = {
                    str(r): int(n) for r, n in by_region.sort_values(ascending=False).items()
                }
    return stats


def section_stats(
    tables: NetworkTables, *, region: str = "all", region_name: str = "France",
    urban_rural: str = "all", area_km2_by_region: Mapping[str, float] | None = None,
) -> dict[str, dict]:
    """Route-network section stats via England's own stats builders (a1, b4, c1, c2, c4, c5, c7, bsa2).

    The builders filter on ``primary_region == region_name``; "all" is national.
    b5 is IRIS-level (frequency vs F-EDI): it comes from the IRIS table, not from here.
    """
    from aequitas.warehouse.stats_builders.correlation import build_correlation_stats
    from aequitas.warehouse.stats_builders.market_concentration import (
        build_market_concentration_stats,
    )
    from aequitas.warehouse.stats_builders.misc import _build_distribution_section
    from aequitas.warehouse.stats_builders.route_frequency import build_route_frequency_stats
    from aequitas.warehouse.stats_builders.urban_rural_gap import build_urban_rural_gap_stats

    rg, rtf, rur = tables.route_geometries, tables.route_trip_frequency, tables.route_urban_rural
    scoped = rg if region == "all" else rg[rg["primary_region"] == region_name]
    if urban_rural != "all":
        scoped = scoped[scoped["urban_rural_classification"] == urban_rural]
    b4 = with_on_demand_routes(
        build_route_frequency_stats(rtf, rur, region, region_name, urban_rural),
        _on_demand_records(rg, rur, region, region_name, urban_rural),
    )
    out: dict[str, dict] = {
        "b4_route_frequency": b4,
        "c1_route_length": _build_distribution_section(rg, region, region_name, "length_km", "route length", "km"),
        "c2_stops_per_route": _build_distribution_section(rg, region, region_name, "stop_count", "stops per route", "stops"),
        "c4_urban_rural_routes": build_urban_rural_gap_stats(
            "c4_urban_rural_routes", pd.DataFrame(), urban_rural, rur, rg, region_name, region),
        "c5_length_vs_frequency": build_correlation_stats("c5_length_vs_frequency", df=scoped),
        "c7_network_topology": topology_stats(rg, region, region_name),
    }
    c4 = out["c4_urban_rural_routes"]
    for old, new in (("n_cross_la", "n_cross_aom"), ("pct_cross_la", "pct_cross_aom")):
        if old in c4:
            c4[new] = c4.pop(old)
    hhi_in = scoped.rename(columns={"agency_name": "agency_name"})
    out["c3_operator_hhi"] = build_market_concentration_stats("c3_operator_hhi", hhi_in, region_name)
    out["bsa2_operator_concentration"] = build_market_concentration_stats(
        "bsa2_operator_concentration", hhi_in, region_name)
    regional = tables.extras.get("hhi_by_region", [])
    out["bsa2_operator_concentration"]["by_region"] = regional
    if area_km2_by_region:
        counts = rg.dropna(subset=["primary_region"]).groupby("primary_region").size()
        rows = [
            {"region": r, "n_routes": int(n), "area_km2": float(area_km2_by_region[r]),
             "routes_per_km2": round(int(n) / float(area_km2_by_region[r]), 4)}
            for r, n in counts.items() if area_km2_by_region.get(r)
        ]
        out["a1_route_density"] = {
            "regions": sorted(rows, key=lambda r: -r["routes_per_km2"]),
            "national_routes_per_km2": round(
                float(counts.sum()) / float(sum(area_km2_by_region.values())), 4),
            "unit": "routes per km²",
        }
    else:
        counts = rg.dropna(subset=["primary_region"]).groupby("primary_region").size()
        out["a1_route_density"] = {
            "regions": [{"region": r, "n_routes": int(n)} for r, n in counts.sort_values(ascending=False).items()],
            "unit": "routes",
            "area_km2_pending": "routes_per_km2 needs FR-1 area_km2 per région (joined at FR-6 integration)",
        }
    return out


# --------------------------------------------------------------------------- public entry


def default_cache_dir(gtfs_dir: Path) -> Path:
    gtfs_dir = Path(gtfs_dir)
    if gtfs_dir.parent.name == "france" and gtfs_dir.parent.parent.name == "raw":
        return gtfs_dir.parent.parent.parent / "processed" / "france" / "nap_cache"
    return gtfs_dir / ".nap_cache"


@contextmanager
def nap_build_lock(cache_dir: Path) -> Iterator[None]:
    """Take the exclusive lock shared by pack builds and the network CLI."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    # Keep the lock file in place so every process locks the same inode.
    with (cache_dir / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"NAP cache {cache_dir} already has a running France build") from exc
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def build_network(
    gtfs_dir: Path, *, mode: str = "bus", geo: FrGeography | None = None,
    cache_dir: Path | None = None, workers: int = 1,
    selection: FeedSelection | None = None,
) -> NetworkTables:
    cache_dir = cache_dir if cache_dir is not None else default_cache_dir(gtfs_dir)
    selection = selection if selection is not None else select_nap_feeds(gtfs_dir)
    t0 = perf_counter()
    national = supply_reference_dates(selection, cache_dir=cache_dir, workers=workers, mode=mode)
    t1 = perf_counter()
    scans = scan_network(
        selection.paths, national, cache_dir,
        workers=workers, mode=mode, repaired_feeds=selection.repaired_feeds,
    )
    bus_supply = scan_bus_supply(selection, cache_dir, workers) if mode == "all" else None
    t2 = perf_counter()
    tables = build_route_tables(
        scans, geo, mode=mode, national=national, bus_supply=bus_supply,
    )
    tables.extras[NATIONAL_REFERENCE_DATES] = national
    tables.extras["feed_selection"] = selection.catalogue_provenance
    tables.extras["timings_s"] = {
        "reference_dates": round(t1 - t0, 1), "scan": round(t2 - t1, 1),
        "assemble": tables.extras.pop("seconds_assemble", None),
    }
    return tables


def _auto_geography(gtfs_dir: Path, cache_dir: Path | None) -> tuple[FrGeography | None, Path | None]:
    """Geography from the standard data/ layout (raw/france/nap_gtfs); None when it is not there."""
    gtfs_dir = Path(gtfs_dir)
    if not (gtfs_dir.parent.name == "france" and gtfs_dir.parent.parent.name == "raw"):
        return None, None
    raw = gtfs_dir.parent.parent
    processed = raw.parent / "processed"
    try:
        return load_geography(raw, cache_dir), processed
    except Exception as exc:  # noqa: BLE001 - raw geography may be unavailable on a first run
        logger.warning("NAP network without geography ({}): regions, urban/rural, cross-AOM stay null", exc)
        return None, processed


def load_nap_network(
    gtfs_dir: Path, *, mode: str = "bus", geo: FrGeography | None = None,
    cache_dir: Path | None = None, workers: int = 1, write: bool = True,
    selection: FeedSelection | None = None,
) -> dict:
    """Section payload for ``sections.py`` (keys kept from the first version, England-depth added).

    Also writes ``route_geometries`` / ``route_trip_frequency`` / ``route_urban_rural``
    parquet (England's contract) under ``data/processed/france`` and returns their paths in
    ``route_table_paths``.
    """
    cache_dir = cache_dir if cache_dir is not None else default_cache_dir(gtfs_dir)
    processed = None
    if geo is None:
        geo, processed = _auto_geography(gtfs_dir, cache_dir)
    tables = build_network(
        gtfs_dir, mode=mode, geo=geo, cache_dir=cache_dir, workers=workers, selection=selection,
    )
    ex = tables.extras
    if not ex.get("n_routes"):
        return {
            "hhi": None, "n_agencies": 0, "n_routes": 0, "agencies": [], "stops_per_route": [],
            "route_length_km": None, "mean_stops_per_route": None, "mode": mode,
            "n_feeds": ex.get("n_feeds", 0),
        }
    if write and processed is not None:
        ex["route_table_paths"] = {k: str(v) for k, v in write_route_tables(tables, processed, mode=mode).items()}
    logger.info(
        "NAP network ({}): {} feeds, {} routes, {} operators, HHI {}, {} trips/day",
        mode, ex["n_feeds"], ex["n_routes"], ex["n_agencies"], ex["hhi"], ex["trips_per_day_national"],
    )
    return ex


def route_tables_key_path(processed_dir: Path, mode: str) -> Path:
    """Sidecar naming the content key the saved route tables were built from."""
    return Path(processed_dir) / "france" / f"route_tables_{mode}.key.json"


ROUTE_TABLES = ("route_geometries", "route_trip_frequency", "route_urban_rural")
# Stored in each route parquet's pandas attrs and in the sidecar key.
ROUTE_GENERATION_ATTR = "aequitas_route_generation"


def route_table_paths(processed_dir: Path, mode: str) -> dict[str, Path]:
    folder = Path(processed_dir) / "france"
    return {name: folder / f"{name}_{mode}.parquet" for name in ROUTE_TABLES}


def write_route_tables(
    tables: NetworkTables, processed_dir: Path, *, mode: str, fingerprint: str | None = None
) -> dict[str, Path]:
    """Persist the three England-contract intermediates beside the IRIS tables.

    ``fingerprint`` is the content key of the feeds, areas, IGN polygons and code.
    The three files are one generation: each is written to a temporary file, then
    all are renamed into place, and the sidecar key (fingerprint and generation id)
    is written last. Each parquet carries the generation id, so a reader can detect
    files from different writes. The old key is removed first, so tables written
    without one (or by an interrupted write) are never reused.
    """
    paths = route_table_paths(processed_dir, mode)
    folder = Path(processed_dir) / "france"
    folder.mkdir(parents=True, exist_ok=True)
    key = route_tables_key_path(processed_dir, mode)
    key.unlink(missing_ok=True)
    generation = uuid4().hex
    staged: dict[str, Path] = {}
    try:
        for name, path in paths.items():
            frame = getattr(tables, name).copy(deep=False)
            frame.attrs = {**frame.attrs, ROUTE_GENERATION_ATTR: generation}
            temp = folder / f".{path.name}.{generation}.tmp"
            staged[name] = temp
            frame.to_parquet(temp, index=False)
        for name, temp in staged.items():
            os.replace(temp, paths[name])
    finally:
        for temp in staged.values():
            temp.unlink(missing_ok=True)
    if fingerprint is not None:
        atomic_json({"fingerprint": fingerprint, "generation": generation}, key)
    return paths


def read_route_tables(processed_dir: Path, mode: str, fingerprint: str) -> NetworkTables | None:
    """Saved route tables built under ``fingerprint``, or None.

    None when the sidecar names another fingerprint, has no generation id, or any
    parquet is missing, unreadable or from another generation than the sidecar.
    """
    try:
        saved = json.loads(route_tables_key_path(processed_dir, mode).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    generation = saved.get("generation") if isinstance(saved, dict) else None
    if not generation or saved.get("fingerprint") != fingerprint:
        return None
    frames = []
    for path in route_table_paths(processed_dir, mode).values():
        try:
            frame = pd.read_parquet(path)
        except (OSError, ValueError) as exc:
            logger.warning("Saved route table {} unreadable: {}", path, exc)
            return None
        if frame.attrs.pop(ROUTE_GENERATION_ATTR, None) != generation:
            return None
        frames.append(frame)
    return NetworkTables(*frames, extras={})


def summarise(extras: dict) -> dict:
    """JSON-safe digest of one network run (what the evidence doc quotes)."""
    keep = (
        "mode", "n_feeds", "n_feeds_scanned", "feeds_failed", "n_routes", "n_agencies", "hhi",
        "hhi_by_region", "urban_rural_routes", "n_cross_aom", "pct_cross_aom", "n_routes_aom_known",
        "length_sources", "n_routes_no_length", "trips_per_day_national", "trips_per_day_saturday",
        "trips_per_day_sunday", "out_of_scope", "dedup", "top_routes", "bottom_routes",
        NATIONAL_REFERENCE_DATES, REFERENCE_DATE_REASONS, "timings_s", "route_table_paths",
    )
    out = {k: extras[k] for k in keep if k in extras}
    out["top_operators"] = extras.get("agencies", [])[:10]
    return out


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="Build the France NAP route network (route-level, deduplicated).")
    ap.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    ap.add_argument("--mode", choices=("bus", "all", "both"), default="both")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--out", type=Path, default=None, help="write the JSON summary here")
    args = ap.parse_args()
    gtfs_dir = args.raw_dir / "france" / "nap_gtfs"
    cache_dir = default_cache_dir(gtfs_dir)
    with nap_build_lock(cache_dir):
        result = {}
        for mode in (("bus", "all") if args.mode == "both" else (args.mode,)):
            t0 = perf_counter()
            extras = load_nap_network(gtfs_dir, mode=mode, workers=args.workers, cache_dir=cache_dir)
            extras["timings_s"] = {**extras.get("timings_s", {}), "total": round(perf_counter() - t0, 1)}
            result[mode] = summarise(extras)
        text = json.dumps(result, indent=1, ensure_ascii=False, default=str)
        if args.out:
            args.out.write_text(text, encoding="utf-8")
        print(text)


if __name__ == "__main__":
    main()
