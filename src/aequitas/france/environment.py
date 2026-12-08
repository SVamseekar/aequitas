"""French annual PM₂.₅ at IRIS grain and the service-quality comparison."""

from __future__ import annotations

import hashlib
import json
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZipFile, is_zipfile

import numpy as np
import pandas as pd
from affine import Affine
from rasterio.crs import CRS
from rasterio.io import DatasetReader

from aequitas.france.constants import COG_GEOGRAPHY_YEAR, IRIS_POLYGONS_FILE
from aequitas.france.demographics import CORRELATIONS, _correlation, zonal_pm25
from aequitas.france.download import read_pinned_iris_polygons
from aequitas.france.process import ARRONDISSEMENT_PARENT

INERIS_YEAR = 2024
PM25_SECTION = "d9d_environment_access"
_COMMUNE_CODE = r"(?:[0-9]{5}|2[AB][0-9]{3})"
_COG_COLUMNS = ["MOD", "DATE_EFF", "TYPECOM_AV", "COM_AV", "TYPECOM_AP", "COM_AP"]
_INCOMPARABLE_BOUNDARIES = "COG movements do not identify comparable whole communes."


def read_cog_movements(
    path: Path, source_year: int = INERIS_YEAR, target_year: int = COG_GEOGRAPHY_YEAR,
) -> pd.DataFrame:
    """Validate the INSEE movement schema and return events between the two vintages."""
    events = pd.read_csv(path, usecols=_COG_COLUMNS, dtype="string")
    dates = pd.to_datetime(events["DATE_EFF"], format="%Y-%m-%d", errors="raise")
    valid = dates.notna() & events["MOD"].str.fullmatch(r"[0-9]{2}", na=False)
    valid &= events[["COM_AV", "COM_AP"]].notna().any(axis=1)
    for side in ("AV", "AP"):
        codes, types = events[f"COM_{side}"], events[f"TYPECOM_{side}"]
        valid &= (codes.isna() & types.isna()) | (
            codes.str.fullmatch(_COMMUNE_CODE, na=False)
            & types.isin(["COM", "COMA", "COMD", "ARM"])
        )
    if events.empty or not valid.all():
        raise ValueError("Invalid INSEE COG commune movement rows")
    start, end = pd.Timestamp(source_year, 1, 1), pd.Timestamp(target_year, 1, 1)
    in_window = dates.gt(start) & dates.le(end)
    return events.assign(DATE_EFF=dates).loc[in_window]


def _commune_successors(
    events: pd.DataFrame,
) -> tuple[dict[str, str | None], dict[str, tuple[str, ...] | None]]:
    """Return the successor codes and the original whole communes behind each merger."""
    crosswalk: dict[str, str | None] = {}
    predecessors: dict[str, tuple[str, ...] | None] = {}
    for _, day in events.groupby("DATE_EFF", sort=True):
        names = day["MOD"].eq("10") & day["COM_AV"].eq(day["COM_AP"]).fillna(False)
        administrative = day["MOD"].isin(["34", "35", "70", "71"])
        retired_subdivisions = day.loc[administrative & day["COM_AV"].ne(day["COM_AP"]), "COM_AV"]
        merges = day["MOD"].isin(["31", "32", "33"])
        territorial = day.loc[~(names | administrative | merges)]
        blocked = set(territorial["COM_AV"].dropna()) | set(territorial["COM_AP"].dropna())
        blocked.update(retired_subdivisions.dropna())

        whole = day.loc[merges & day["TYPECOM_AV"].eq("COM") & day["TYPECOM_AP"].eq("COM")]
        destinations_by_code = whole.groupby("COM_AV")["COM_AP"].unique()
        for code, destinations in destinations_by_code.items():
            if len(destinations) != 1:
                blocked.add(code)
                blocked.update(destinations)
        changes: dict[str, str | None] = dict.fromkeys(blocked)
        for code, destinations in destinations_by_code.items():
            target = destinations[0] if len(destinations) == 1 else None
            changes[code] = target if code not in blocked and target not in blocked else None
        day_predecessors: dict[str, tuple[str, ...] | None] = dict.fromkeys(blocked)
        for target, rows in whole.groupby("COM_AP"):
            # A new successor contributes territory only if COG lists it as a predecessor.
            changes.setdefault(target, target)
            incoming: set[str] = set()
            for code in rows["COM_AV"].unique():
                parts = predecessors.get(code, (code,))
                if changes[code] != target or parts is None:
                    day_predecessors[target] = None
                    break
                incoming.update(parts)
            else:
                day_predecessors[target] = tuple(sorted(incoming))
        for code in day.loc[merges & day["TYPECOM_AV"].eq("COM"), "COM_AV"].dropna():
            changes.setdefault(code, None)
        predecessors.update(day_predecessors)
        current_codes = {code: code for code in changes}
        current_codes.update(crosswalk)
        crosswalk = {code: changes.get(current, current) for code, current in current_codes.items()}
    return crosswalk, predecessors


def _commune_weights(frame: pd.DataFrame, column: str) -> pd.Series:
    codes = frame["CODGEO"].str.strip().str.upper()
    weights = pd.to_numeric(frame[column], errors="coerce").astype(float)
    valid = codes.str.fullmatch(_COMMUNE_CODE, na=False) & ~codes.duplicated(keep=False)
    return pd.Series(weights[valid].to_numpy(), index=codes[valid])


def _area_weights(raw_france: Path) -> tuple[pd.Series, str | None]:
    from aequitas.france.environment_download import COMMUNE_AREAS_DATASET, COMMUNE_AREAS_FILENAME

    empty = pd.Series(dtype=float)
    try:
        payload = (raw_france / COMMUNE_AREAS_FILENAME).read_bytes()
    except FileNotFoundError:
        return empty, None
    try:
        receipt = json.loads(
            (raw_france / COMMUNE_AREAS_DATASET / "latest.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return empty, "The INSEE pre-merger area CSV receipt is missing or unreadable."
    digest = hashlib.sha256(payload).hexdigest()
    if not isinstance(receipt, dict) or receipt.get("csv_sha256") != digest:
        return empty, "The INSEE pre-merger area CSV SHA-256 does not match its receipt."
    rows = pd.read_csv(BytesIO(payload), usecols=["CODGEO", "SUPERF"], dtype={"CODGEO": "string"})
    return _commune_weights(rows, "SUPERF"), None


def _merged_pm25(
    predecessors: dict[str, tuple[str, ...] | None],
    values: pd.Series,
    raw_france: Path,
) -> tuple[dict[str, float], dict[str, str]]:
    concentrations: dict[str, float] = {}
    reasons: dict[str, str] = {}
    population_columns = {"CODGEO", "PMUN21"}
    populations = areas = None
    area_reason = None
    for target, codes in predecessors.items():
        if codes is None:
            reasons[target] = _INCOMPARABLE_BOUNDARIES
            continue
        observations = values.reindex(codes)
        if observations.isna().any():
            reasons[target] = "INERIS PM₂.₅ is missing at least one predecessor concentration."
            continue
        if len(codes) == 1:
            concentrations[target] = float(observations.iloc[0])
            continue
        if populations is None:
            path = raw_france / "grille_densite_7_niveaux_2024.xlsx"
            populations = pd.Series(dtype=float)
            if path.is_file():
                rows = pd.read_excel(
                    path, sheet_name="Grille_Densite", header=4,
                    usecols=lambda name: name in population_columns,
                    dtype={"CODGEO": "string"},
                )
                if population_columns.issubset(rows.columns):
                    populations = _commune_weights(rows, "PMUN21")
        weights = populations.reindex(codes)
        if not (np.isfinite(weights).all() and weights.ge(0).all() and weights.sum() > 0):
            if areas is None:
                areas, area_reason = _area_weights(raw_france)
            weights = areas.reindex(codes)
            if not (np.isfinite(weights).all() and weights.gt(0).all()):
                reasons[target] = (
                    area_reason or "Complete pre-merger population or area weights are unavailable."
                )
                continue
        concentrations[target] = float(np.average(observations, weights=weights))
    return concentrations, reasons


def read_ineris_pm25(path: Path) -> pd.Series:
    """Read the 2024 PM₂.₅ annual means without loading the historical panel."""
    code, date, pollutant, value = "geocode_commune", "date_mesure", "polluant", "valeur"
    with pd.read_csv(
        path, usecols=[code, date, pollutant, value], dtype="string", chunksize=200_000
    ) as chunks:
        selected = [
            chunk.loc[
                chunk[date].eq(f"{INERIS_YEAR}-01-01") & chunk[pollutant].eq("PM2.5"), [code, value]
            ]
            for chunk in chunks
        ]
    rows = pd.concat(selected, ignore_index=True)
    codes = rows[code].str.strip().str.upper()
    if (
        rows.empty
        or not codes.str.fullmatch(_COMMUNE_CODE, na=False).all()
        or codes.duplicated().any()
    ):
        raise ValueError("INERIS 2024 PM2.5 must contain unique, valid commune codes")
    values = pd.to_numeric(rows[value], errors="coerce")
    invalid = values.isna() | ~np.isfinite(values) | values.lt(0)
    if (rows[value].notna() & invalid).any() or not values.notna().any():
        raise ValueError("Invalid INERIS PM2.5 concentration")
    return pd.Series(values.to_numpy(dtype=float, na_value=np.nan), index=codes, name="pm25_ug_m3")


def commune_pm25(iris_codes: pd.Series, values: pd.Series) -> pd.Series:
    """Use arrondissement observations when published, otherwise their parent commune."""
    codes = iris_codes.astype("string").str.strip().str.upper().str[:5]
    parents = codes.replace(ARRONDISSEMENT_PARENT)
    return codes.map(values).where(codes.isin(values.index), parents.map(values))


def read_eea_pm25(path: Path) -> tuple[np.ma.MaskedArray, Affine, CRS]:
    """Validate and read EEA's north-up 1 km annual mean concentration GeoTIFF."""
    import rasterio
    from rasterio.io import MemoryFile

    def read(grid: DatasetReader) -> tuple[np.ma.MaskedArray, Affine, CRS]:
        transform = grid.transform
        if (
            grid.driver != "GTiff"
            or grid.count != 1
            or grid.crs is None
            or grid.crs.to_epsg() != 3035
            or not np.allclose((transform.a, transform.e), (1000, -1000))
            or transform.b
            or transform.d
        ):
            raise ValueError("Expected one north-up EEA 1 km PM2.5 band in EPSG:3035")
        values = grid.read(1, masked=True)
        valid = values.compressed()
        if not (np.isfinite(valid) & (valid >= 0)).any():
            raise ValueError("EEA PM2.5 grid contains no valid concentrations")
        return values, transform, grid.crs

    if not is_zipfile(path):
        with rasterio.open(path) as grid:
            return read(grid)
    with ZipFile(path) as archive:
        rasters = [
            name
            for name in archive.namelist()
            if name.lower().endswith((".tif", ".tiff"))
            and not any(
                tag in Path(name).stem.lower()
                for tag in ("uncert", "rmse", "error", "variance", "population")
            )
        ]
        if len(rasters) != 1:
            raise ValueError("Expected exactly one EEA annual PM2.5 concentration raster")
        with MemoryFile(archive.read(rasters[0])) as memory, memory.open() as grid:
            return read(grid)


def load_pm25_by_iris(
    path: Path, source: dict[str, Any], iris_codes: pd.Series, polygons: Path
) -> pd.DataFrame:
    if source["resolution"] == "commune":
        from aequitas.france.environment_download import COG_DATASET, load_snapshot

        cog = load_snapshot(path.parents[2], COG_DATASET)
        if cog is None or cog[1]["year"] < COG_GEOGRAPHY_YEAR:
            source["cog_unavailable"] = True
            return pd.DataFrame({"iris_code": iris_codes, "pm25_ug_m3": np.nan})
        cog_path, source["commune_crosswalk"] = cog
        crosswalk, predecessors = _commune_successors(
            read_cog_movements(cog_path, source["year"], COG_GEOGRAPHY_YEAR)
        )
        values = read_ineris_pm25(path)
        parents = iris_codes.astype("string").str.strip().str.upper().str[:5].replace(
            ARRONDISSEMENT_PARENT
        )
        changed = parents.isin(crosswalk)
        communes = parents.where(~changed, parents.map(crosswalk))
        targets = communes[changed].dropna().unique()
        # The polygon path still points to the France inputs when the COG archive is staged.
        merged, reasons = _merged_pm25(
            {target: predecessors.get(target) for target in targets}, values, polygons.parent,
        )
        commune_values = communes.map(values).where(~changed, communes.map(merged))
        iris_values = commune_pm25(iris_codes, values).where(~changed, commune_values)
        cog_unmatched = changed & commune_values.isna()
        iris_reasons = communes.map(reasons).mask(
            cog_unmatched & communes.isna(), _INCOMPARABLE_BOUNDARIES,
        )
        return pd.DataFrame(
            {
                "iris_code": iris_codes,
                "pm25_ug_m3": iris_values,
                "pm25_ug_m3_reason": iris_reasons.mask(
                    iris_values.isna() & ~changed, "No INERIS PM₂.₅ value for this commune."
                ),
                "pm25_commune_code": communes,
                "pm25_commune_ug_m3": commune_values,
                "pm25_cog_unmatched": cog_unmatched,
            }
        )

    if polygons.name != IRIS_POLYGONS_FILE:
        raise ValueError(f"PM₂.₅ grid requires the pinned {IRIS_POLYGONS_FILE}, got {polygons}.")
    shapes, _receipt = read_pinned_iris_polygons(polygons.parent)
    shapes = shapes.rename(columns={"code_iris": "iris_code"})
    shapes = shapes.loc[shapes["iris_code"].isin(iris_codes)]
    return zonal_pm25(shapes, *read_eea_pm25(path))


def environment_result(
    areas: pd.DataFrame,
    source: dict[str, Any] | None,
    scope: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    x, y, x_label, y_label = CORRELATIONS[PM25_SECTION]
    frame = areas.reindex(columns=["iris_code", x, y, "fedi_decile"]).copy()
    frame[x] = pd.to_numeric(frame[x], errors="coerce").replace([np.inf, -np.inf], np.nan)
    frame[x] = frame[x].where(frame[x].ge(0)) if source else np.nan
    commune_source = bool(source and source["resolution"] == "commune")
    if commune_source:
        communes = areas.reindex(columns=["pm25_commune_code"])["pm25_commune_code"]
        concentrations = areas.get("pm25_commune_ug_m3", frame[x])
    else:
        communes = frame["iris_code"].astype("string").str[:5].replace(ARRONDISSEMENT_PARENT)
        concentrations = frame[x]
    population = areas.reindex(columns=["population"])["population"]
    pairs = pd.DataFrame({
        "commune": communes,
        x: concentrations,
        y: pd.to_numeric(frame[y], errors="coerce"),
        "population": pd.to_numeric(population, errors="coerce"),
    }).replace([np.inf, -np.inf], np.nan).dropna()
    pairs = pairs.loc[pairs["population"].gt(0)]
    weights = pairs.groupby("commune")["population"].sum()
    means = pairs[[x, y]].mul(pairs["population"], axis=0).groupby(pairs["commune"]).sum()
    means = means.div(weights, axis=0).reset_index()
    payload = _correlation(
        means, "commune", x, y, x_label, "Population-weighted SQI",
        f"{y_label} vs PM₂.₅ by commune — {scope}",
    )
    stats, chart = payload["stats"], payload["chart_data"]
    cog_unmatched = areas.get("pm25_cog_unmatched")
    stats.update(
        source=source,
        resolution=source["resolution"] if source else None,
        geography_level="commune",
        n_communes=stats["n"],
        n_iris_with_pm25=int(frame[x].count()),
        n_iris_unmatched_cog=int(cog_unmatched.sum()) if cog_unmatched is not None else None,
    )
    if commune_source and "pm25_ug_m3_reason" in areas:
        stats["pm25_unavailable_reasons"] = areas["pm25_ug_m3_reason"].value_counts().to_dict()
    deciles = frame.groupby("fedi_decile")[x].agg(["count", "median"]).reindex(range(1, 11))
    stats["median_pm25_by_decile"] = [
        {
            "decile": int(d),
            "median_pm25_ug_m3": float(row["median"]) if pd.notna(row["median"]) else None,
            "n_iris": int(row["count"]) if pd.notna(row["count"]) else 0,
        }
        for d, row in deciles.iterrows()
    ]
    caveat = (
        "Pearson r is descriptive. Each commune contributes one observation. "
        "SQI is population-weighted across matched IRIS in the selected filter."
    )
    if commune_source:
        caveat += " Maps and F-EDI decile medians use IRIS-level values."
        if stats["n_iris_unmatched_cog"]:
            caveat += (
                f" COG changes left {stats['n_iris_unmatched_cog']:,} IRIS "
                "without a comparable concentration."
            )
        if source.get("fallback_reason"):
            caveat += f" {source['fallback_reason']}"
        stats["p_value"] = None
        if chart:
            chart["p_value"] = None
    if chart:
        chart["note"] = caveat
    stats["caveat"] = caveat
    stats["reason"] = (
        "No validated annual PM₂.₅ source snapshot."
        if source is None
        else f"No validated INSEE commune movements snapshot through COG {COG_GEOGRAPHY_YEAR}."
        if source.get("cog_unavailable")
        else "Pearson r requires at least three matched communes and variation in both measures."
        if stats["r"] is None
        else None
    )
    return stats, chart
