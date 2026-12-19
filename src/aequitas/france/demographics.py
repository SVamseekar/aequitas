"""France FR-1 census, geography, and socioeconomic exhibits."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from hashlib import sha256
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
from affine import Affine
from loguru import logger
from scipy.spatial.distance import cdist

from aequitas.france.constants import (
    COG_GEOGRAPHY_YEAR,
    FR_REGIONS,
    IGN_IRIS_FEATURES,
    IRIS_TABLE_FILE,
)
from aequitas.france.process import ARRONDISSEMENT_PARENT
from aequitas.intelligence.chart_data_builder import (
    build_horizontal_bar,
    build_kpi_tiles,
    build_scatter_regression,
)
from aequitas.warehouse.stats_builders.correlation import pearson_stats
from aequitas.warehouse.stats_builders.ranking import build_ranking_stats

REGIONS = {code: name for _slug, name, code in FR_REGIONS}
POPULATION_REFERENCE_2023 = 66_165_815
POPULATION_VINTAGE = "INSEE RP 2023 (Mélodi)"
BUS_SERVICE_FILE = "iris_table_bus.parquet"
# BPE 2025 nomenclature (labels checked in INSEE's DS_BPE_2025 metadata): food retail (hypermarché,
# supermarché, supérette, épicerie, boulangerie-pâtisserie), pharmacy, post (bureau, relais, agence)
# and schools (maternelle, primaire, élémentaire). Local essential-service count for d9e.
BPE_ESSENTIAL_SERVICES = frozenset(
    {
        "B104",
        "B105",
        "B201",
        "B202",
        "B207",
        "D307",
        "A206",
        "A207",
        "A208",
        "C107",
        "C108",
        "C109",
    }
)
# Published population-based categories counted in the same unit (Infractions).
CRIME_CATEGORIES = (
    "Vols avec armes",
    "Vols violents sans arme",
    "Destructions et dégradations volontaires",
)

POPULATION_FILTERS = {
    "SEX": "_T",
    "AGE": "_T",
    "IMMI": "_T",
    "NATIONALITY_TYPE": "_T",
    "HAR": "_T",
    "RP_MEASURE": "POP",
}
LABOUR_FILTERS = {
    "SEX": "_T",
    "AGE": "Y15T64",
    "EMPSTA_ENQ": "_T",
    "EDUC": "_T",
    "RP_MEASURE": "POP",
}
ACTIVITY_FILTERS = {
    "WKTIME": "_T",
    "SEX": "_T",
    "AGE": "Y_GE15",
    "EMPFORM": "_T",
    "EMPSTA_ENQ": "1",
    "RP_MEASURE": "POP",
}
HOUSING_FILTERS = {
    "OCS": "DW_MAIN",
    "L_STAY": "_T",
    "TDW": "_T",
    "NRG_SRC": "_T",
    "CARS": "_T",
    "RP_MEASURE": "DWELLINGS",
    "CARPARK": "_T",
    "NOR": "_T",
    "TSH": "_T",
    "BUILD_END": "_T",
    "UFS": "_T",
}
CENSUS_SELECTORS = {
    "population": (
        POPULATION_FILTERS,
        {
            "population": {},
            "elderly_65plus": {"AGE": "Y_GE65"},
            "immigrants": {"IMMI": "1"},
        },
    ),
    "employment": (
        LABOUR_FILTERS,
        {
            "working_age_population": {},
            "active_15_64": {"EMPSTA_ENQ": "1T2"},
            "employed_15_64": {"EMPSTA_ENQ": "1"},
            "unemployed_15_64": {"EMPSTA_ENQ": "2"},
        },
    ),
    "activity": (ACTIVITY_FILTERS, {"employed_residents_15plus": {}}),
    "housing": (
        HOUSING_FILTERS,
        {
            "main_residences": {},
            "no_car_households": {"CARS": "C0"},
            "hlm_households": {"TSH": "221"},
        },
    ),
}

CORRELATIONS = {
    "d1_coverage_deprivation": ("fedi_score", "stops_per_1k", "F-EDI 2021", "Stop density"),
    "d2_coverage_unemployment": (
        "unemp_rate",
        "trips_per_capita",
        "Unemployment rate (%)",
        "Trips per capita",
    ),
    "d3_coverage_car": (
        "no_car_share",
        "trips_per_capita",
        "Car-free households (%)",
        "Trips per capita",
    ),
    "d4_coverage_elderly": (
        "elderly_share",
        "trips_per_capita",
        "Population aged 65+ (%)",
        "Trips per capita",
    ),
    "d5_coverage_income": (
        "median_disposable_income",
        "trips_per_capita",
        "Median disposable income (€/consumption unit)",
        "Trips per capita",
    ),
    "d9a_health_access": (
        "gp_apl",
        "trips_per_capita",
        "GP consultations per resident/year (APL)",
        "Trips per capita",
    ),
    "d9b_employment_access": (
        "employment_rate",
        "trips_per_capita",
        "Employment rate, ages 15–64 (%)",
        "Trips per capita",
    ),
    "d9c_crime_access": (
        "crime_per_1k",
        "sqi",
        "Selected recorded offences per 1,000 residents",
        "Service quality index",
    ),
    "d9d_environment_access": (
        "pm25_ug_m3",
        "sqi",
        "Annual mean PM₂.₅ (µg/m³)",
        "Service quality index",
    ),
    "d9e_barriers_access": (
        "bpe_service_count",
        "trips_per_capita",
        "Local essential services (count)",
        "Trips per capita",
    ),
    "f3_ethnic_access": ("immig_share", "stops_per_1k", "Immigrant residents (%)", "Stop density"),
}
SHARE_COLUMNS = {
    "unemp_rate",
    "no_car_share",
    "elderly_share",
    "employment_rate",
    "immig_share",
    "hlm_share",
}
STOP_LABEL = "Stops per 1,000 residents"
ORIGINS_FILE = "iris_origins.parquet"
MAX_ORIGINS = 3
ORIGIN_SPACING_M = 200


def _codes(values: pd.Series, width: int) -> pd.Series:
    text = values.astype("string").str.strip().str.upper().str.replace(r"\.0$", "", regex=True)
    valid = text.str.fullmatch(r"[0-9]+|2[AB][0-9]+").fillna(False) & text.str.len().le(
        width
    ).fillna(False)
    return text.where(valid).str.zfill(width)


def _numeric(values: pd.Series) -> pd.Series:
    if not pd.api.types.is_numeric_dtype(values):
        values = values.astype("string").str.replace(",", ".", regex=False)
    return pd.to_numeric(values, errors="coerce").astype(float).replace([np.inf, -np.inf], np.nan)


def _strict_keys(frame: pd.DataFrame, key: str) -> pd.DataFrame:
    if frame[key].isna().any():
        raise ValueError(f"missing {key}")
    if frame[key].duplicated().any():
        raise ValueError(f"duplicate {key}")
    return frame


def _ratio(numerator: pd.Series, denominator: pd.Series) -> pd.Series:
    return _numeric(numerator).div(_numeric(denominator).where(lambda value: value.gt(0)))


def _iris_source(frame: pd.DataFrame, key: str = "iris_code") -> pd.DataFrame:
    out = frame.rename(columns={key: "iris_code"}).copy()
    out["iris_code"] = _codes(out["iris_code"], 9)
    return _strict_keys(out, "iris_code")


def build_commune_crosswalk(
    movements: pd.DataFrame,
    codes: Iterable[str],
    source_year: int,
    target_year: int,
) -> dict[str, tuple[str, ...]]:
    """Return all successor COM codes at 1 January, without allocating counts across splits."""
    if not 2021 <= source_year <= target_year <= 2026:
        raise ValueError("expected forward COG vintages between 2021 and 2026")
    dates = pd.to_datetime(movements["DATE_EFF"], errors="raise")
    active = movements.loc[
        dates.gt(pd.Timestamp(source_year, 1, 1))
        & dates.le(pd.Timestamp(target_year, 1, 1))
        & movements["TYPECOM_AV"].eq("COM")
        & movements["TYPECOM_AP"].eq("COM")
    ]
    mapping = {code: {code} for code in codes}
    for _, same_day in active.groupby("DATE_EFF", sort=True):
        successors = same_day.groupby("COM_AV")["COM_AP"].agg(set).to_dict()
        mapping = {
            origin: set().union(*(successors.get(code, {code}) for code in destinations))
            for origin, destinations in mapping.items()
        }
    return {code: tuple(sorted(destinations)) for code, destinations in mapping.items()}


def _affected_communes(movements: pd.DataFrame, source_year: int, target_year: int) -> set[str]:
    """Identify codes on either end of non-identity COM changes, including reused merge codes."""
    dates = pd.to_datetime(movements["DATE_EFF"], errors="raise")
    changed = movements.loc[
        dates.gt(pd.Timestamp(source_year, 1, 1))
        & dates.le(pd.Timestamp(target_year, 1, 1))
        & movements["TYPECOM_AV"].eq("COM")
        & movements["TYPECOM_AP"].eq("COM")
        & movements["COM_AV"].ne(movements["COM_AP"])
    ]
    return set(changed["COM_AV"]) | set(changed["COM_AP"])


def build_iris_geography(shapes: gpd.GeoDataFrame, cog: pd.DataFrame) -> gpd.GeoDataFrame:
    """Project the COG 2025 metropolitan partition to Lambert-93 and measure its area."""
    columns = {col: col.upper() for col in shapes.columns if col != shapes.geometry.name}
    shapes = shapes.rename(columns=columns)
    out = _iris_source(shapes[["CODE_IRIS", shapes.geometry.name]], "CODE_IRIS")
    local = cog.loc[cog["TYPECOM"].isin(["COM", "ARM"]), ["COM", "COMPARENT", "REG"]].copy()
    local["COM"] = _codes(local["COM"], 5)
    local["COMPARENT"] = _codes(local["COMPARENT"], 5)
    local["REG"] = _codes(local["REG"], 2)
    _strict_keys(local, "COM")
    out["local_code"] = out["iris_code"].str[:5]
    out = out.merge(local, left_on="local_code", right_on="COM", how="left", validate="many_to_one")
    out = out.loc[out["REG"].isin(REGIONS)].to_crs(2154).copy()
    out["geometry"] = out.geometry.make_valid()
    out["area_km2"] = (out.geometry.area / 1_000_000).where(lambda value: value.gt(0))
    out["com"] = out["COMPARENT"].fillna(out["COM"])
    out["region"] = out["REG"].map(REGIONS)
    out["geography_level"] = np.where(out["iris_code"].str.endswith("0000"), "commune", "IRIS")
    return out[
        ["iris_code", "com", "region", "geography_level", "area_km2", "geometry"]
    ].reset_index(drop=True)


def _census_keys(source: pd.DataFrame) -> pd.DataFrame:
    keys = source.loc[
        source["GEO_OBJECT"].isin(["IRIS", "COM"]), ["GEO", "GEO_OBJECT"]
    ].drop_duplicates()
    area = keys["GEO_OBJECT"].eq("IRIS")
    keys["iris_code"] = _codes(keys["GEO"], 9).where(area, _codes(keys["GEO"], 5) + "0000")
    subdivided = set(keys.loc[area, "iris_code"].str[:5])
    return keys.loc[area | ~keys["iris_code"].str[:5].isin(subdivided)]


def require_census_grid(geography: pd.DataFrame, census: pd.DataFrame) -> None:
    """Require the metropolitan census IRIS, undivided communes and population total.

    RP 2023 is published on the IRIS geography of 1 January 2025. Polygons from any other
    edition leave areas without census rows, and census totals are never split across them.
    """
    grid = set(_strict_keys(geography, "iris_code")["iris_code"])
    census = _strict_keys(census, "iris_code")
    metropolitan = census.loc[~census["iris_code"].str.startswith("97")]
    published = set(metropolitan["iris_code"])
    if grid != published:
        extra, missing = sorted(grid - published), sorted(published - grid)
        communes = sorted({code[:5] for code in (*extra, *missing)})
        raise ValueError(
            f"IRIS polygons do not match the RP 2023 IRIS geography: {len(extra)} polygon codes "
            f"have no census row, {len(missing)} census codes have no polygon; communes "
            f"{', '.join(communes[:20])}{' ...' if len(communes) > 20 else ''}"
        )
    if len(grid) != IGN_IRIS_FEATURES:
        raise ValueError(
            f"RP 2023 IRIS grid has {len(grid):,} areas; expected {IGN_IRIS_FEATURES:,}."
        )
    population = _numeric(metropolitan["population"])
    if not population.ge(0).all():
        raise ValueError("RP 2023 IRIS grid has missing or invalid metropolitan population values.")
    total = population.sum()
    # Mélodi publishes fractional counts. The metropolitan reference is in whole persons.
    if round(total) != POPULATION_REFERENCE_2023:
        raise ValueError(
            f"RP 2023 IRIS grid population is {total:,.4f}; expected {POPULATION_REFERENCE_2023:,}."
        )


def select_census_counts(
    source: pd.DataFrame,
    measures: Mapping[str, Mapping[str, str]],
    *,
    totals: Mapping[str, str],
) -> pd.DataFrame:
    """Select published Mélodi cells once per IRIS or non-subdivided commune."""
    source = source.loc[source["TIME_PERIOD"].astype(str).eq("2023")]
    keys = _strict_keys(_census_keys(source), "iris_code")
    out = keys.set_index(["GEO", "GEO_OBJECT"])[["iris_code"]].sort_values("iris_code")
    for name, overrides in measures.items():
        mask = pd.Series(True, index=source.index)
        for column, value in (totals | overrides).items():
            mask &= source[column].astype("string").eq(value).fillna(False)
        selected = source.loc[mask & source["GEO_OBJECT"].isin(["IRIS", "COM"])]
        if selected.empty:
            raise ValueError(f"2023 census measure {name} absent")
        selected = selected.set_index(["GEO", "GEO_OBJECT"])["OBS_VALUE"]
        if selected.index.has_duplicates:
            raise ValueError(f"duplicate cells for {name}")
        out[name] = _numeric(selected)
    return out.reset_index(drop=True)


def _zip_csv(archive: ZipFile, suffix: str) -> str:
    names = [
        name
        for name in archive.namelist()
        if Path(name).name.endswith(suffix) and not Path(name).name.startswith("meta_")
    ]
    if len(names) != 1:
        raise ValueError(f"expected one CSV ending in {suffix} in {archive.filename}")
    return names[0]


def read_census(path: Path, theme: str) -> pd.DataFrame:
    """Read a plain CSV, Mélodi CSV ZIP, or the same published Parquet release."""
    totals, measures = CENSUS_SELECTORS[theme]
    columns = ["GEO", "GEO_OBJECT", "TIME_PERIOD", "OBS_VALUE", *totals]
    if path.suffix == ".parquet":
        source = pd.read_parquet(path, columns=columns)
    elif path.suffix == ".zip":
        with ZipFile(path) as archive, archive.open(_zip_csv(archive, "_data.csv")) as csv:
            source = pd.read_csv(csv, sep=";", dtype="string", usecols=columns)
    else:
        source = pd.read_csv(path, sep=";", dtype="string", usecols=columns)
    return select_census_counts(source, measures, totals=totals)


def read_rp2023_census(raw: Path, theme: str) -> pd.DataFrame:
    """Read the RP 2023 Mélodi release used by France warehouse demographics."""
    return read_census(raw / f"fr1_{theme}_2023_melodi.zip", theme)


def read_filosofi(path: Path) -> pd.DataFrame:
    """Read the 2021 disposable-income release and keep suppressed cells missing."""
    with ZipFile(path) as archive, archive.open(_zip_csv(archive, "_DISP.csv")) as csv:
        source = pd.read_csv(csv, sep=";", dtype="string", usecols=["IRIS", "DISP_MED21"])
    out = _iris_source(source, "IRIS").rename(columns={"DISP_MED21": "median_disposable_income"})
    out["median_disposable_income"] = _numeric(out["median_disposable_income"])
    return out


def read_filosofi_population_grid(path: Path) -> Iterator[gpd.GeoDataFrame]:
    """Read the metropolitan 200 m cells in batches, including INSEE's imputed counts."""
    with ZipFile(path) as archive, archive.open(_zip_csv(archive, "carreaux_200m_met.csv")) as csv:
        for chunk in pd.read_csv(
            csv,
            usecols=["idcar_200m", "ind"],
            dtype={"idcar_200m": "string", "ind": float},
            chunksize=100_000,
        ):
            # The INSPIRE coordinates describe the lower-left corner in LAEA.
            corners = chunk["idcar_200m"].str.extract(r"^CRS3035RES200mN(?P<y>\d+)E(?P<x>\d+)$")
            if corners.isna().any().any():
                raise ValueError(f"invalid metropolitan 200 m cell identifier in {path}")
            weight = chunk["ind"]
            positive = weight.gt(0) & np.isfinite(weight)
            centres = corners.loc[positive].astype(float) + 100
            yield gpd.GeoDataFrame(
                {"ind": weight.loc[positive]},
                geometry=gpd.points_from_xy(centres.x, centres.y),
                crs=3035,
            )


def split_cells_by_overlap(
    cells: gpd.GeoDataFrame, polygons: np.ndarray, tree: shapely.STRtree
) -> tuple[np.ndarray, np.ndarray, np.ndarray, int, float]:
    """Split each cell's ``ind`` over the polygons (EPSG:3035) by overlap area of its 200 m square.

    Renormalize over the total IRIS-covered area so each cell with positive overlap keeps its
    full population. Filosofi counts households geolocated in France. Counted residents live
    on the IRIS-covered land, so treating sea or foreign territory outside coverage as
    populated would discard real residents when assigning counts to IRIS.

    Return the polygon index, population share, and Lambert-93 point of each piece, followed
    by the count and total population of cells with less than half of their 40,000 m² covered.
    This diagnostic includes cells with zero coverage. The point is the piece centroid, or a
    point on the piece when a concave or multipart piece has its centroid outside the IRIS.
    """
    centres = shapely.get_coordinates(cells.to_crs(3035).geometry.array)
    squares = shapely.box(
        centres[:, 0] - 100, centres[:, 1] - 100, centres[:, 0] + 100, centres[:, 1] + 100
    )
    cell_index, area_index = tree.query(squares, predicate="intersects")
    pieces = shapely.intersection(squares[cell_index], polygons[area_index])
    overlap = shapely.area(pieces)
    keep = overlap > 0
    cell_index, area_index = cell_index[keep], area_index[keep]
    pieces, overlap = pieces[keep], overlap[keep]
    covered = np.bincount(cell_index, weights=overlap, minlength=len(squares))
    population = cells["ind"].to_numpy()
    weights = population[cell_index] * overlap / covered[cell_index]
    if not np.isclose(weights.sum(), population[covered > 0].sum(), rtol=1e-9):
        raise ValueError("IRIS overlap weights do not conserve covered cell population")

    below_half = covered < 20_000
    inside = shapely.centroid(pieces)
    outside = ~shapely.intersects(pieces, inside)
    inside[outside] = shapely.point_on_surface(pieces[outside])
    metric = shapely.get_coordinates(gpd.GeoSeries(inside, crs=3035).to_crs(2154).array)
    return area_index, weights, metric, int(below_half.sum()), float(population[below_half].sum())


def _medoid(xy: np.ndarray, weights: np.ndarray, block: int = 1_000) -> int:
    """Index of the point with the smallest weighted sum of distances to all points."""
    # Blocks bound the memory of the pairwise distances for large rural communes.
    costs = [cdist(xy[start : start + block], xy) @ weights for start in range(0, len(xy), block)]
    return int(np.argmin(np.concatenate(costs)))


def _origin_pieces(xy: np.ndarray, weights: np.ndarray) -> np.ndarray:
    """Indices of the medoid, then the most populated pieces at least 200 m from every choice."""
    chosen = [_medoid(xy, weights)]
    for candidate in np.argsort(-weights, kind="stable"):
        if len(chosen) == MAX_ORIGINS:
            break
        if np.linalg.norm(xy[chosen] - xy[candidate], axis=1).min() >= ORIGIN_SPACING_M:
            chosen.append(int(candidate))
    return np.array(chosen)


def _medoid_origins(
    index: np.ndarray, weights: np.ndarray, xy: np.ndarray
) -> tuple[np.ndarray, np.ndarray, dict[str, float | None], pd.DataFrame]:
    """Choose the origin pieces per polygon and compare the medoid with the weighted mean.

    Return the polygon indices, their medoid coordinates, the median and 10th percentile
    over polygons of the population share within 500 m of each candidate origin, and one
    row per chosen piece (polygon index, rank with the medoid first, x, y, population).
    The population of a chosen piece includes every unchosen piece nearest to it.
    """
    # A fixed piece order makes ties independent of the cell batch order.
    order = np.lexsort((xy[:, 1], xy[:, 0], index))
    index, weights, xy = index[order], weights[order], xy[order]
    areas, starts = np.unique(index, return_index=True)
    origins = np.empty((len(areas), 2))
    shares = np.empty((len(areas), 2))
    picks, ranks = [np.empty(0, dtype=int)], [np.empty(0, dtype=int)]
    assigned = [np.empty(0)]
    ends = np.append(starts[1:], len(index))[: len(starts)]
    for row, (start, end) in enumerate(zip(starts, ends, strict=True)):
        points, population = xy[start:end], weights[start:end]
        chosen = _origin_pieces(points, population)
        picks.append(start + chosen)
        ranks.append(np.arange(len(chosen)))
        nearest = cdist(points, points[chosen]).argmin(axis=1)
        assigned.append(np.bincount(nearest, weights=population, minlength=len(chosen)))
        origins[row] = points[chosen[0]]
        candidates = (np.average(points, axis=0, weights=population), origins[row])
        for column, origin in enumerate(candidates):
            near = np.linalg.norm(points - origin, axis=1) <= 500
            shares[row, column] = population[near].sum() / population.sum()
    summary: dict[str, float | None] = {}
    for column, name in enumerate(("mean", "medoid")):
        for statistic, q in (("median", 50), ("p10", 10)):
            value = float(np.percentile(shares[:, column], q)) if len(areas) else None
            summary[f"pop_share_500m_{name}_{statistic}"] = value
    pick = np.concatenate(picks)
    pieces = pd.DataFrame(
        {
            "area": index[pick],
            "origin_rank": np.concatenate(ranks),
            "x": xy[pick, 0],
            "y": xy[pick, 1],
            "population": np.concatenate(assigned),
        }
    )
    return areas, origins, summary, pieces


def weighted_iris_origins(
    legacy: pd.DataFrame, shapes: gpd.GeoDataFrame, cell_batches: Iterable[gpd.GeoDataFrame]
) -> pd.DataFrame:
    """One origin per IRIS: the first element of ``weighted_iris_origin_pieces``."""
    return weighted_iris_origin_pieces(legacy, shapes, cell_batches)[0]


def _origin_list(
    iris: pd.DataFrame, codes: pd.Series, area_codes: pd.Index, chosen: pd.DataFrame
) -> pd.DataFrame:
    """Long table of routing origins. An IRIS without grid weight keeps its legacy point."""
    columns = ["iris_code", "lat", "lon", "origin_shift_m", "origin_method"]
    base = iris[columns].assign(code=codes.to_numpy())
    chosen = chosen.assign(code=area_codes.to_numpy()[chosen.area.to_numpy()])
    out = base.merge(chosen.drop(columns="area"), on="code", how="left", validate="one_to_many")
    found = out.x.notna()
    wgs84 = gpd.GeoSeries(gpd.points_from_xy(out.x[found], out.y[found]), crs=2154).to_crs(4326)
    out.loc[found, "lat"] = wgs84.y.to_numpy()
    out.loc[found, "lon"] = wgs84.x.to_numpy()
    out["origin_rank"] = out.origin_rank.fillna(0).astype(int)
    total = out.groupby("iris_code").population.transform("sum")
    out["weight"] = (out.population / total).where(found, 1.0)
    return out[[*columns, "origin_rank", "population", "weight"]].reset_index(drop=True)


def weighted_iris_origin_pieces(
    legacy: pd.DataFrame, shapes: gpd.GeoDataFrame, cell_batches: Iterable[gpd.GeoDataFrame]
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Replace legacy WGS84 origins with the population-weighted medoid of 200 m cell pieces.

    Each cell is the true 200 m square (centre +/- 100 m in EPSG:3035, an equal-area grid). It is
    intersected with the IRIS polygons and its count is split by overlap area, so a cell straddling
    a boundary is shared between the IRIS and none is dropped. The origin is the piece point with
    the smallest population-weighted sum of distances to all pieces of the IRIS, in EPSG:2154.
    Unlike the weighted mean, it cannot fall in empty land between populated places.

    Return the IRIS table and the routing origin list: up to three pieces per IRIS (the medoid,
    then the most populated pieces at least 200 m apart). Each is weighted by the share of the
    IRIS population that is nearer to it than to the other chosen pieces.
    """
    out = legacy.copy()
    codes = _codes(out["iris_code"], 9)
    areas = _iris_source(shapes, "code_iris")
    areas = areas.loc[areas["iris_code"].isin(codes)].set_index("iris_code")
    polygons = shapely.make_valid(areas.geometry.to_crs(3035).array)
    areas = areas.to_crs(2154)
    tree = shapely.STRtree(polygons)
    indices = [np.empty(0, dtype=int)]
    populations = [np.empty(0)]
    locations = [np.empty((0, 2))]
    cells_below_half = 0
    population_below_half = 0.0
    grid_population = 0.0
    for cells in cell_batches:
        cells = cells.loc[cells["ind"].gt(0) & np.isfinite(cells["ind"])].to_crs(3035)
        if cells.empty:
            continue
        grid_population += float(cells["ind"].sum())
        area_index, weights, metric, low_count, low_population = split_cells_by_overlap(
            cells, polygons, tree
        )
        cells_below_half += low_count
        population_below_half += low_population
        indices.append(area_index)
        populations.append(weights)
        locations.append(metric)

    weights = np.concatenate(populations)
    weighted, xy, near_shares, chosen = _medoid_origins(
        np.concatenate(indices), weights, np.concatenate(locations)
    )
    points = gpd.GeoSeries(
        gpd.points_from_xy(xy[:, 0], xy[:, 1]), index=areas.index[weighted], crs=2154
    )
    metric_points = points.reindex(codes)
    legacy_points = gpd.GeoSeries(
        gpd.points_from_xy(out["lon"], out["lat"]), index=metric_points.index, crs=4326
    ).to_crs(2154)
    valid_legacy = np.isfinite(out["lat"]) & np.isfinite(out["lon"])
    out["origin_shift_m"] = np.where(valid_legacy, 0.0, np.nan)
    has_weight = metric_points.notna().to_numpy()
    shift = metric_points.distance(legacy_points).to_numpy()
    out.loc[has_weight, "origin_shift_m"] = shift[has_weight]
    wgs84 = metric_points.to_crs(4326)
    out.loc[has_weight, "lat"] = wgs84.y.to_numpy()[has_weight]
    out.loc[has_weight, "lon"] = wgs84.x.to_numpy()[has_weight]
    out["origin_method"] = np.where(
        has_weight, "filosofi_200m_2021_medoid", "legacy_no_grid_weight"
    )
    diagnostics = {
        "filosofi_grid_population": grid_population,
        "filosofi_allocated_population": float(weights.sum()),
        "cells_below_half_coverage": cells_below_half,
        "population_below_half_coverage": population_below_half,
        **near_shares,
    }
    out.attrs.update(diagnostics)
    pieces = _origin_list(out, codes, areas.index, chosen)
    logger.info("Weighted IRIS origins: {}; routing origins: {}", diagnostics, len(pieces))
    return out, pieces


def apply_processed_origins(areas: pd.DataFrame, processed: Path) -> pd.DataFrame:
    """Override origin columns with the processed medoid list, so a rebuild keeps them."""
    path = processed / ORIGINS_FILE
    if not path.is_file():
        logger.warning("No {}: keeping the input table origins", path)
        return areas
    medoid = pd.read_parquet(path)
    medoid = medoid.loc[medoid.origin_rank.eq(0)].set_index("iris_code", verify_integrity=True)
    absent = int((~areas.iris_code.isin(medoid.index)).sum())
    if absent:
        raise ValueError(f"{absent} IRIS missing from {path}. Refresh with reach --supply-only.")
    out = areas.copy()
    for column in ("lat", "lon", "origin_shift_m", "origin_method"):
        if column in medoid:
            out[column] = out.iris_code.map(medoid[column])
    return out


def iris_snapshot_sha256(
    areas: pd.DataFrame, *, text: tuple[str, ...], numeric: tuple[str, ...],
) -> str:
    """Fingerprint IRIS inputs independently of row order and parquet dtypes."""
    rows = areas.set_index("iris_code", verify_integrity=True).sort_index()
    labels = rows.reindex(columns=list(text)).astype("string")
    numbers = rows.reindex(columns=list(numeric)).astype("float64")
    csv = pd.concat([labels, numbers], axis=1).to_csv(
        float_format="%.17g", lineterminator="\n",
    )
    return sha256(csv.encode()).hexdigest()


def align_origin_table(
    table: pd.DataFrame, geography: pd.DataFrame, legacy: pd.DataFrame, cog: pd.DataFrame,
) -> pd.DataFrame:
    """Return ``table`` with exactly the IRIS of ``geography``, in a stable order.

    Rows of IRIS absent from the grid are dropped. A grid IRIS without a row gets its
    identity (commune, region, names, IRIS type) from the pinned polygons and the COG; every
    other column is null for it until the full pack rebuild writes the table again.
    """
    grid = geography.set_index("iris_code", verify_integrity=True)
    kept = table.loc[table["iris_code"].isin(grid.index)]
    added = grid.index.difference(pd.Index(kept["iris_code"])).sort_values()
    dropped = sorted(set(table["iris_code"]) - set(grid.index))
    if dropped or len(added):
        logger.warning(
            "IRIS table aligned to the pinned grid: {} dropped ({}), {} added ({})",
            len(dropped), ", ".join(dropped), len(added), ", ".join(added),
        )
    if not len(added):
        return kept.reset_index(drop=True)
    slug = {name: slug for slug, name, _code in FR_REGIONS}
    local = cog.loc[cog["TYPECOM"].isin(["COM", "ARM"])].set_index("COM")
    new = pd.DataFrame({"iris_code": added})
    new["com"] = grid.loc[added, "com"].to_numpy()
    new["region"] = grid.loc[added, "region"].map(slug).to_numpy()
    commune = new["iris_code"].str[:5]
    for column, source in (("reg", "REG"), ("dep", "DEP")):
        if source in local:
            new[column] = commune.map(local[source]).to_numpy()
    names = legacy.reindex(added)
    for column in ("name", "commune_name", "type_iris"):
        if column in names:
            new[column] = names[column].to_numpy()
    out = pd.concat([kept, new.reindex(columns=kept.columns)], ignore_index=True)
    out["iris_code"] = out["iris_code"].astype(kept["iris_code"].dtype)
    # Keep integer and boolean columns typed now that the added rows hold nulls.
    for column in kept.columns:
        if pd.api.types.is_bool_dtype(kept[column]):
            out[column] = out[column].astype("boolean")
        elif pd.api.types.is_integer_dtype(kept[column]):
            out[column] = out[column].astype("Int64")
    return out


def write_processed_origins(raw: Path, processed: Path) -> None:
    """Refresh routing coordinates and piece weights on the pinned IRIS grid.

    The table keeps its input columns, including its population, for IRIS on the grid of
    the pinned IGN CONTOURS-IRIS edition. It loses IRIS that are not on that grid and gains
    grid IRIS it lacks (see ``align_origin_table``). The grid must equal the RP 2023 IRIS set.
    """
    from aequitas.france.destinations import atomic_parquet
    from aequitas.france.download import read_pinned_iris_polygons

    path = processed / IRIS_TABLE_FILE
    shapes, _receipt = read_pinned_iris_polygons(raw)
    cog = pd.read_csv(raw / f"fr1_cog_{COG_GEOGRAPHY_YEAR}.csv", dtype=str)
    geography = build_iris_geography(shapes, cog)
    require_census_grid(geography, read_rp2023_census(raw, "population"))
    legacy = pd.read_parquet(raw / "iris_centroids_vertex_mean.parquet").set_index(
        "iris_code", verify_integrity=True
    )
    absent = geography["iris_code"].loc[~geography["iris_code"].isin(legacy.index)]
    if len(absent):
        raise ValueError(
            f"{len(absent)} grid IRIS missing from iris_centroids_vertex_mean.parquet "
            f"(e.g. {', '.join(absent.head(5))}). Rebuild it with download_iris_origins."
        )
    table = align_origin_table(pd.read_parquet(path), geography, legacy, cog)
    iris, pieces = weighted_iris_origin_pieces(
        legacy.loc[table.iris_code].reset_index(),
        shapes,
        read_filosofi_population_grid(raw / "fr1_filosofi_200m_2021.zip"),
    )
    origins = iris.set_index("iris_code", verify_integrity=True)
    for column in ("lat", "lon", "origin_shift_m", "origin_method"):
        table[column] = table.iris_code.map(origins[column])
    table.attrs.update(origins.attrs)
    atomic_parquet(pieces, processed / ORIGINS_FILE)
    atomic_parquet(table, path)


def read_fedi(path: Path) -> pd.DataFrame:
    """Load the metropolitan F-EDI score and the publisher's ordinal quintile."""
    source = pd.read_excel(path, sheet_name="EDI2021_IRIS", dtype={"IRIS": str})
    out = _iris_source(source[["IRIS", "EDI2021", "quintileEDI2021"]], "IRIS")
    out = out.rename(columns={"EDI2021": "fedi_score", "quintileEDI2021": "fedi_quintile"})
    out["fedi_score"] = _numeric(out["fedi_score"])
    out["fedi_quintile"] = _numeric(out["fedi_quintile"]).where(out["fedi_score"].notna())
    return out


def read_bpe_counts(
    path: Path,
    universe: pd.DataFrame,
    service_types: Iterable[str] = BPE_ESSENTIAL_SERVICES,
) -> pd.DataFrame:
    """Sum published BPE facility counts per IRIS of ``universe`` (columns iris_code, com).

    Commune totals include equipment with an unknown IRIS, including equipment recorded
    against a municipal arrondissement. IRIS counts require a known allocation.
    """
    with ZipFile(path) as archive, archive.open(_zip_csv(archive, ".csv")) as csv:
        source = pd.read_csv(
            csv, sep=";", dtype="string", usecols=["GEO", "FACILITY_TYPE", "OBS_VALUE"]
        )
    chosen = source.loc[source["FACILITY_TYPE"].isin(set(service_types))].copy()
    chosen["value"] = _numeric(chosen["OBS_VALUE"])
    unlocated = chosen["GEO"].str.endswith("_IND").fillna(False)
    by_iris = (
        chosen.loc[~unlocated]
        .assign(iris_code=lambda f: _codes(f["GEO"], 9))
        .groupby("iris_code")["value"]
        .sum()
    )
    unlocated_counts = (
        chosen.loc[unlocated]
        .assign(local_code=lambda f: _codes(f["GEO"].str.removesuffix("_IND"), 5))
        .groupby("local_code")["value"]
        .sum()
    )
    return _bpe_area_counts(universe, by_iris, unlocated_counts)


def _bpe_area_counts(
    universe: pd.DataFrame, located: pd.Series, unlocated: pd.Series,
) -> pd.DataFrame:
    out = universe[["iris_code", "com"]].copy()
    local_codes = out["iris_code"].str[:5]
    known = out["iris_code"].map(located).fillna(0)
    # A commune-coded unknown location can belong to any of its arrondissements.
    local_extra = local_codes.map(unlocated).fillna(0)
    commune_only = out["com"].ne(local_codes)
    parent_extra = out["com"].map(unlocated).fillna(0).where(commune_only, 0)
    local_sizes = local_codes.map(local_codes.value_counts())
    commune_sizes = out["com"].map(out["com"].value_counts())
    allocated = (local_extra.eq(0) | local_sizes.eq(1)) & (
        parent_extra.eq(0) | commune_sizes.eq(1)
    )
    out["bpe_service_count"] = (known + local_extra + parent_extra).where(allocated)

    parent_codes = unlocated.index.to_series().replace(ARRONDISSEMENT_PARENT)
    unknown_by_commune = unlocated.groupby(parent_codes).sum()
    totals = known.groupby(out["com"]).sum().add(unknown_by_commune, fill_value=0)
    out["bpe_commune_service_count"] = out["com"].map(totals)
    return out.drop(columns="com")


def read_apl(path: Path, sheet: str = "APL 2024") -> pd.DataFrame:
    """Read the DREES GP APL (consultations per standardised inhabitant per year) by commune."""
    source = pd.read_excel(
        path, sheet_name=sheet, header=8, skiprows=[9], dtype={"Code commune INSEE": str}
    )
    out = pd.DataFrame(
        {
            "com": _codes(source["Code commune INSEE"], 5),
            "gp_apl": _numeric(source["APL aux médecins généralistes"]),
        }
    )
    return _strict_keys(out.dropna(subset=["com"]), "com")


def stable_communes(
    movements: pd.DataFrame, communes: Iterable[str], source_year: int, target_year: int
) -> set[str]:
    """Communes whose code and territory are unchanged between two COG vintages."""
    return set(communes) - _affected_communes(movements, source_year, target_year)


def read_density(path: Path) -> pd.DataFrame:
    """Read the INSEE 2025 municipal density grid."""
    source = pd.read_excel(path, sheet_name="Maille communale", header=4, dtype={"CODGEO": str})
    out = pd.DataFrame(
        {"com": _codes(source["CODGEO"], 5), "density_level": _numeric(source["DENS7"])}
    )
    return _strict_keys(out.dropna(subset=["com"]), "com")


def count_bpe_services(
    geography: pd.DataFrame,
    records: pd.DataFrame,
    service_types: Iterable[str] = BPE_ESSENTIAL_SERVICES,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Count listed equipment at each supported grain and flag uncertain IRIS allocation."""
    service = records.loc[records["TYPEQU"].isin(service_types)]
    raw_iris = service["iris_code"].astype("string")
    iris_codes = _codes(raw_iris, 9)
    local_codes = _codes(service["com"], 5)
    ind = raw_iris.str.endswith("_IND", na=False)
    local_codes = local_codes.where(~ind, _codes(raw_iris.str.removesuffix("_IND"), 5))
    located = iris_codes.isin(geography["iris_code"])
    counts = _bpe_area_counts(
        geography, iris_codes[located].value_counts(), local_codes[~located].value_counts()
    )
    communes = geography[["com"]].assign(bpe_service_count=counts["bpe_commune_service_count"])
    return counts[["iris_code", "bpe_service_count"]], communes.drop_duplicates("com")


def build_crime_rates(source: pd.DataFrame) -> pd.DataFrame:
    """Sum selected published infraction counts only where all components are available."""
    selected = source.loc[
        source["annee"].astype(str).eq("2025")
        & source["indicateur"].isin(CRIME_CATEGORIES)
        & source["unite_de_compte"].eq("Infraction")
    ].copy()
    selected["com"] = _codes(selected["CODGEO_2026"], 5)
    selected["insee_pop"] = _numeric(selected["insee_pop"])
    selected["nombre"] = _numeric(selected["nombre"]).where(selected["est_diffuse"].eq("diff"))
    counts = selected.pivot(index="com", columns="indicateur", values="nombre").reindex(
        columns=CRIME_CATEGORIES
    )
    population = selected.groupby("com")["insee_pop"].agg(["min", "max", "count"])
    same_population = population["min"].where(
        population["min"].eq(population["max"]) & population["count"].eq(len(CRIME_CATEGORIES))
    )
    observed = counts.sum(axis=1, min_count=len(CRIME_CATEGORIES))
    return pd.DataFrame(
        {
            "crime_per_1k": 1000 * _ratio(observed, same_population),
            "crime_offences": observed,
            "crime_population": same_population,
        }
    ).reset_index()


def load_commune_observations(
    folder: Path, geography: pd.DataFrame, apl_sheet: str = "APL 2024",
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load DREES APL and SSMSI crime at their published, comparable COG geographies."""
    moves = pd.concat(
        [pd.read_csv(path, dtype=str) for path in sorted(folder.glob("fr1_cog_movements_*.csv"))],
        ignore_index=True,
    ).drop_duplicates()
    parents = geography["com"]
    local = geography["iris_code"].str[:5]
    health = read_apl(folder / "fr1_apl.xlsx", apl_sheet)
    crime = build_crime_rates(pd.read_parquet(folder / "fr1_crime_2025.parquet"))
    frames = []
    for source, year in ((health, 2023), (crime, 2025)):
        stable = stable_communes(moves, parents, year, 2026)
        eligible = stable | set(local[parents.isin(stable)])
        frames.append(source.loc[source["com"].isin(eligible)])
    return frames[0], frames[1]


def _commune_observation_codes(areas: pd.DataFrame, published: pd.Series) -> pd.Series:
    """Prefer the arrondissement row when published, including unavailable values."""
    local = areas["iris_code"].str[:5]
    return local.where(local.isin(published), areas["com"]).where(
        lambda codes: codes.isin(published)
    )


def attach_commune_observations(
    areas: pd.DataFrame, *, health: pd.DataFrame | None, crime: pd.DataFrame | None,
) -> pd.DataFrame:
    """Attach the published geography, metric value and field-level reason to each IRIS."""
    out = areas.copy()
    for source, field, label, missing_value in (
        (health, "gp_apl", "DREES GP APL", "DREES did not publish a GP APL value for this area."),
        (crime, "crime_per_1k", "SSMSI crime",
         "SSMSI did not publish all inputs for the selected-offence rate for this area."),
    ):
        if source is None:
            continue
        codes = _commune_observation_codes(out, source["com"]).astype("string")
        values = codes.map(source.set_index("com", verify_integrity=True)[field]).astype(float)
        missing_row = f"No comparable {label} observation for this area or its parent commune."
        out[f"{field}_commune_code"] = codes
        out[field] = values
        out[f"{field}_reason"] = pd.Series(missing_value, index=out.index, dtype="string").where(
            codes.notna(), missing_row
        ).where(values.isna())
    return out


def zonal_pm25(
    geography: gpd.GeoDataFrame,
    values: np.ndarray,
    transform: Affine,
    crs: Any,  # noqa: ANN401 - any pyproj-compatible CRS
) -> pd.DataFrame:
    """Area-weight valid grid-cell intersections, including zones smaller than a pixel."""
    if transform.b or transform.d or transform.a <= 0 or transform.e >= 0:
        raise ValueError("expected a north-up PM2.5 grid")
    polygons = geography.to_crs(crs)
    raster = np.ma.asarray(values, dtype=float).filled(np.nan)
    raster[~np.isfinite(raster) | (raster < 0)] = np.nan
    inverse = ~transform
    means = np.full(len(polygons), np.nan)
    coverage = np.full(len(polygons), np.nan)
    for index, shape in enumerate(polygons.geometry):
        if shape is None or shape.is_empty or shape.area <= 0:
            continue
        left, bottom, right, top = shape.bounds
        col_start, row_start = np.floor(inverse @ (left, top)).astype(int)
        col_end, row_end = np.ceil(inverse @ (right, bottom)).astype(int)
        rows, cols = np.mgrid[
            max(0, row_start) : min(raster.shape[0], row_end),
            max(0, col_start) : min(raster.shape[1], col_end),
        ]
        samples = raster[rows, cols]
        valid = np.isfinite(samples)
        if not valid.any():
            coverage[index] = 0
            continue
        x = transform.c + cols[valid] * transform.a
        y = transform.f + rows[valid] * transform.e
        cells = shapely.box(x, y + transform.e, x + transform.a, y)
        weights = shapely.area(shapely.intersection(shape, cells))
        coverage[index] = min(1.0, weights.sum() / shape.area)
        if weights.sum() > 0:
            means[index] = np.average(samples[valid], weights=weights)
    return pd.DataFrame(
        {
            "iris_code": geography["iris_code"].to_numpy(),
            "pm25_ug_m3": means,
            "pm25_coverage": coverage,
        }
    )


def _join_iris(
    left: pd.DataFrame, right: pd.DataFrame
) -> tuple[pd.DataFrame, dict[str, int | float]]:
    right = _iris_source(right)
    overlap = (set(left.columns) & set(right.columns)) - {"iris_code"}
    if overlap:
        raise ValueError(f"overlapping source columns: {sorted(overlap)}")
    matched = int(left["iris_code"].isin(right["iris_code"]).sum())
    total = len(left)
    return left.merge(right, on="iris_code", how="left", validate="one_to_one"), {
        "matched": matched,
        "total": total,
        "rate": matched / total if total else 0.0,
    }


def build_iris_table(
    geography: pd.DataFrame,
    sources: Mapping[str, pd.DataFrame],
    *,
    density: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, dict[str, dict[str, int | float]]]:
    """Assemble one row per area and recompute all ratios from their recorded components."""
    result = _iris_source(geography)
    joins = {}
    for name, source in sources.items():
        result, joins[name] = _join_iris(result, source)
    if density is not None:
        result = result.merge(density, on="com", how="left", validate="many_to_one")
        level = result["density_level"].where(result["density_level"].between(1, 7))
        result["urban_rural"] = level.map(
            {**dict.fromkeys(range(1, 5), "urban"), **dict.fromkeys(range(5, 8), "rural")}
        )
    for metric, numerator, denominator, multiplier in (
        ("elderly_share", "elderly_65plus", "population", 1),
        ("immig_share", "immigrants", "population", 1),
        ("unemp_rate", "unemployed_15_64", "active_15_64", 1),
        ("activity_rate", "active_15_64", "working_age_population", 1),
        ("employment_rate", "employed_15_64", "working_age_population", 1),
        ("no_car_share", "no_car_households", "main_residences", 1),
        ("hlm_share", "hlm_households", "main_residences", 1),
        ("trips_per_capita", "weekday_trips", "population", 1),
        ("stops_per_1k", "stop_count", "population", 1000),
    ):
        if {numerator, denominator} <= set(result.columns):
            result[metric] = multiplier * _ratio(result[numerator], result[denominator])
    return result, joins


def _commune_service(iris: pd.DataFrame) -> pd.DataFrame:
    """Aggregate the complete service numerator/denominator before computing commune rates."""
    work = iris.reindex(columns=["com", "population", "weekday_trips", "sqi"]).copy()
    for name in ["population", "weekday_trips", "sqi"]:
        work[name] = _numeric(work[name])
    work["weighted_sqi"] = (work["sqi"] * work["population"]).where(work["population"].ne(0), 0)
    group = work.groupby("com")
    metrics = ["population", "weekday_trips", "weighted_sqi"]
    totals = group[metrics].sum(min_count=1).where(group[metrics].count().eq(group.size(), axis=0))
    return totals.assign(
        trips_per_capita=_ratio(totals["weekday_trips"], totals["population"]),
        sqi=_ratio(totals["weighted_sqi"], totals["population"]),
    ).reset_index()


def _correlation(
    frame: pd.DataFrame,
    key: str,
    x: str,
    y: str,
    x_label: str,
    y_label: str,
    title: str,
) -> dict[str, Any]:
    pair = frame.reindex(columns=[key, x, y]).copy()
    pair[x] = _numeric(pair[x]) * (100 if x in SHARE_COLUMNS else 1)
    pair[y] = _numeric(pair[y])
    pair = pair.dropna().sort_values(key)
    n = len(pair)
    stats = {"x_label": x_label, "y_label": y_label, "n": n, "n_observations": n}
    if n < 3 or pair[x].nunique() < 2 or pair[y].nunique() < 2:
        return {
            "stats": {**stats, "r": None, "p_value": None, "insufficient_data": True},
            "chart_data": {},
        }
    result = pearson_stats(pair[x], pair[y])
    chart = build_scatter_regression(pair, x, y, key, title, x_label, y_label)
    return {
        "stats": {
            **stats,
            "r": result.r,
            "p_value": result.p_value,
            "strength": result.strength,
            "direction": result.direction,
        },
        "chart_data": chart,
    }


def build_section_results(
    iris: pd.DataFrame,
    *,
    health: pd.DataFrame | None = None,
    crime: pd.DataFrame | None = None,
    region: str = "all",
    urban_rural: str = "all",
) -> dict[str, dict[str, Any]]:
    """Return England-compatible stats and charts, with France-native metric labels and grains."""
    ranking_id = "a2_stop_density"
    scoped = iris if region == "all" else iris.loc[iris["region"].eq(region)]
    if urban_rural != "all":
        scoped = scoped.loc[scoped["urban_rural"].eq(urban_rural)]
    ranking = build_ranking_stats(ranking_id, scoped, iris, region, region)
    chart = {}
    if ranking:
        if region == "all":
            means = iris.groupby("region")["stops_per_1k"].mean().dropna()
            chart = build_horizontal_bar(
                means.rename_axis("label").reset_index(name="value"),
                "Stop density by région",
                STOP_LABEL,
                "Région",
                float(means.mean()),
            )
        else:
            chart = build_kpi_tiles(
                [
                    {"label": region, "value": ranking["value"], "unit": ranking["unit"]},
                    {
                        "label": "National average",
                        "value": ranking["national_avg"],
                        "unit": ranking["unit"],
                    },
                    {"label": "vs National", "value": ranking["vs_national_pct"], "unit": "%"},
                ],
                "Stop density by région",
            )
    results = {ranking_id: {"stats": ranking, "chart_data": chart}}

    commune = _commune_service(iris)
    sources = {"d9a_health_access": health, "d9c_crime_access": crime}
    commune_and_arrondissement = commune
    if health is not None or crime is not None:
        local = iris["iris_code"].str[:5]
        arrondissement = local.isin(ARRONDISSEMENT_PARENT) & local.ne(iris["com"])
        arrondissement_service = _commune_service(
            iris.loc[arrondissement].assign(com=local[arrondissement])
        )
        commune_and_arrondissement = pd.concat(
            [commune, arrondissement_service], ignore_index=True,
        )
    if "bpe_commune_service_count" in iris:
        bpe_counts = iris.groupby("com")["bpe_commune_service_count"].first()
        commune["bpe_service_count"] = commune["com"].map(bpe_counts)
    if region != "all":
        commune = commune.loc[commune["com"].isin(scoped["com"])]
    if urban_rural != "all":
        commune = commune.loc[commune["com"].isin(scoped["com"])]
    for section, (x, y, x_label, title_y) in CORRELATIONS.items():
        y_label = STOP_LABEL if y == "stops_per_1k" else title_y
        key, frame, level = "iris_code", scoped, "IRIS / undivided commune"
        if section in ("d9a_health_access", "d9c_crime_access", "d9e_barriers_access"):
            key, frame, level = "com", commune, "commune"
            source = sources.get(section)
            if source is not None:
                codes = _commune_observation_codes(scoped, source[key]).dropna()
                frame = commune_and_arrondissement.loc[
                    commune_and_arrondissement[key].isin(codes)
                ].merge(source[[key, x]], on=key, how="left", validate="one_to_one")
                if codes.isin(ARRONDISSEMENT_PARENT).any():
                    level = "commune / municipal arrondissement"
        payload = _correlation(frame, key, x, y, x_label, y_label, f"{y_label} vs {x_label}")
        payload["stats"]["geography_level"] = level
        if payload["chart_data"]:
            payload["chart_data"]["geography_level"] = level
        if section == "d9e_barriers_access":
            payload["housing"] = _correlation(
                scoped,
                "iris_code",
                "hlm_share",
                y,
                "HLM households (%)",
                y_label,
                "Trips per capita vs HLM household share",
            )
        results[section] = payload
    return results


def _read_service_inputs(warehouse: Path) -> pd.DataFrame:
    """Read the NAP service columns (FR-2 owns them) without opening the warehouse for writing."""
    import duckdb

    with duckdb.connect(str(warehouse), read_only=True) as con:
        return con.execute(
            "select iris_code, stop_count, weekday_trips, sqi from lsoa_demographics"
        ).df()


def run_france_demographics(
    raw_dir: Path,
    warehouse: Path,
    *,
    bpe_types: Iterable[str] = BPE_ESSENTIAL_SERVICES,
    apl_sheet: str = "APL 2024",
) -> dict[str, Any]:
    """Build the metropolitan IRIS table and the twelve FR-1 section payloads from raw downloads.

    Returns ``table`` (one row per IRIS or undivided commune), ``results`` (section -> stats and
    chart_data), ``joins`` (per-source match counts) and ``totals`` (national sums).
    """
    from aequitas.france.download import read_pinned_iris_polygons

    folder = raw_dir / "france"
    cog = pd.read_csv(folder / f"fr1_cog_{COG_GEOGRAPHY_YEAR}.csv", dtype=str)
    shapes, _receipt = read_pinned_iris_polygons(folder)
    geography = build_iris_geography(shapes, cog)
    sources = {
        theme: read_rp2023_census(folder, theme)
        for theme in ("population", "employment", "activity", "housing")
    }
    require_census_grid(geography, sources["population"])
    sources["filosofi"] = read_filosofi(folder / "fr1_filosofi_disposable_2021.zip")
    sources["fedi"] = read_fedi(folder / "fr1_fedi_2021.xlsx")
    sources["bpe"] = read_bpe_counts(folder / "fr1_bpe_counts_2025.zip", geography, bpe_types)
    sources["service"] = _read_service_inputs(warehouse)
    table, joins = build_iris_table(
        geography.drop(columns="geometry"),
        sources,
        density=read_density(folder / "fr1_density_2025.xlsx"),
    )

    apl, crime = load_commune_observations(folder, table, apl_sheet)
    table = attach_commune_observations(table, health=apl, crime=crime)
    geography_codes = table["iris_code"].str[:5]
    geographies = table.loc[~geography_codes.duplicated()]
    total = len(geographies)
    for name, field in (("apl", "gp_apl"), ("crime", "crime_per_1k")):
        matched = int(geographies[f"{field}_commune_code"].count())
        joins[name] = {
            "matched": matched, "total": total, "rate": matched / total if total else 0.0,
        }
    results = build_section_results(table, health=apl, crime=crime)
    totals = {
        "iris_rows": len(table),
        "population": float(table["population"].sum(min_count=1)),
        "population_reference_2023": POPULATION_REFERENCE_2023,
        "area_km2_populated": int(table["area_km2"].notna().sum()),
    }
    return {"table": table, "results": results, "joins": joins, "totals": totals}


def evidence_report(root: Path) -> dict[str, Any]:
    """Run the builders and compare national totals with INSEE's commune-grain census release.

    Nothing is written; the figures feed docs/parity/FR-1_evidence.md.
    """
    raw = root / "data" / "raw"
    out = run_france_demographics(raw, root / "data" / "aequitas_france.duckdb")
    table = out["table"]
    columns = ["GEO", "GEO_OBJECT", "TIME_PERIOD", "OBS_VALUE", "SEX", "AGE", "RP_MEASURE"]
    with (
        ZipFile(raw / "france/fr1_population_communes_2023_melodi.zip") as archive,
        archive.open(_zip_csv(archive, "_data.csv")) as csv,
    ):
        census = pd.read_csv(csv, sep=";", dtype="string", usecols=columns)
    wanted = {"TIME_PERIOD": "2023", "SEX": "_T", "AGE": "_T", "RP_MEASURE": "POP", "GEO_OBJECT": "COM"}
    for column, value in wanted.items():
        census = census.loc[census[column].eq(value)]
    cog = pd.read_csv(raw / "france" / f"fr1_cog_{COG_GEOGRAPHY_YEAR}.csv", dtype=str)
    metro = set(cog.loc[cog["TYPECOM"].eq("COM") & cog["REG"].isin(REGIONS), "COM"])
    communes = census.loc[census["GEO"].isin(metro)]
    out["totals"].update(
        {
            "insee_commune_level_population_metropolitan": float(_numeric(communes["OBS_VALUE"]).sum()),
            "insee_commune_rows": len(communes),
            "metropolitan_communes_in_cog": len(metro),
            "area_km2_total": float(table["area_km2"].sum()),
            "unmatched_census_iris": table.loc[table["population"].isna(), "iris_code"].tolist(),
        }
    )
    return out


if __name__ == "__main__":
    import json
    import sys

    report = evidence_report(Path(sys.argv[1] if len(sys.argv) > 1 else "."))
    print(
        json.dumps({"totals": report["totals"], "joins": report["joins"]}, indent=1, default=float)
    )
    for name, payload in report["results"].items():
        info = payload["stats"]
        print(
            name,
            {key: info.get(key) for key in ("n", "r", "p_value", "geography_level")},
            payload["chart_data"].get("type"),
        )
