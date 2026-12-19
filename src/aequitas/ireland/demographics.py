"""Ireland IE-1 area inputs and within-Republic indicator construction."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

_INCOME_CODES = {"GPIIA01C01": "median_gross_income_eur", "GPIIA01C03": "median_net_income_eur"}
HP_UNAVAILABLE = "Pobal HP 2022 source is unavailable."
HP_RANK_UNAVAILABLE = "A Pobal HP decile could not be calculated from the available scores."
HP_COUNTY_ONLY = "Pobal HP values are available only as county means for this fallback geography."
HP_PROVENANCE_COLUMNS = ("hp_note", "hp_url", "hp_relative_reason", "hp_decile_reason")


def record_hp_provenance(
    areas: pd.DataFrame,
    *,
    missing_note: str,
    note: str | None = None,
    url: str | None = None,
    grain: str | None = None,
) -> None:
    """Record the source and missing fields of the HP values being published."""
    matched = areas["hp_relative"].notna()
    has_scores = matched.any()
    areas.attrs["hp_join"] = note if has_scores else missing_note
    areas.attrs["hp_url"] = url if has_scores else None
    notes = pd.Series(note, index=areas.index, dtype="string")
    areas["hp_note"] = notes.where(matched, missing_note)
    areas["hp_url"] = pd.Series(url, index=areas.index, dtype="string").where(matched)
    areas["hp_relative_reason"] = areas["hp_note"].where(~matched)
    areas["hp_decile_reason"] = areas["hp_note"].where(~matched, HP_RANK_UNAVAILABLE).where(
        areas["hp_decile"].isna()
    )
    if has_scores and grain is not None:
        areas.attrs["ie1_pobal_grain"] = grain
    else:
        areas.attrs.pop("ie1_pobal_grain", None)


def restrict_county_hp(areas: pd.DataFrame) -> pd.DataFrame:
    """Keep fallback county means out of Small Area scores and ranks."""
    if areas.empty or "county_hp_relative" in areas:
        return areas
    grain = areas.attrs.get("ie1_pobal_grain")
    legacy_counties = (
        grain is None and "sa_code" in areas
        and areas["sa_code"].astype("string").str.startswith("HP-", na=False).all()
    )
    if grain != "county" and not legacy_counties:
        return areas
    return areas.assign(
        county_hp_relative=areas.get("hp_relative"),
        hp_relative=np.nan,
        hp_relative_reason=HP_COUNTY_ONLY,
        hp_decile=np.nan,
        hp_decile_reason=HP_COUNTY_ONLY,
        hp_equity_decile=np.nan,
        imd_score=np.nan,
        imd_decile=np.nan,
    )


def apply_pm25_residuals(grid: pd.Series, offsets: pd.Series) -> tuple[pd.Series, int]:
    """Add station residuals to the EEA grid; a negative result keeps the grid cell value."""
    corrected = grid + offsets.fillna(0)
    negative = corrected.lt(0)
    return corrected.where(~negative, grid), int(negative.sum())


def read_pobal_sa(path: Path) -> pd.Series:
    fields = ["small_area_id", "pobal_hp_index_2022"]
    csv = pd.read_csv(path, usecols=fields, dtype=str)
    keys = csv["small_area_id"].astype("string").str.strip()
    if csv.empty or keys.isna().any() or not keys.is_unique:
        raise ValueError("Invalid Pobal Small Area identifiers")
    values = pd.to_numeric(csv["pobal_hp_index_2022"], errors="coerce")
    return values.where(np.isfinite(values)).set_axis(keys)


def attach_pobal_sa(areas: pd.DataFrame, scores: pd.Series) -> pd.DataFrame:
    from aequitas.ireland.download import POBAL_SA_QUERY
    from aequitas.ireland.process import hp_decile_from_relative

    keys = areas["sa_pub"].astype("string").str.strip()
    values = keys.map(scores)
    ranks = hp_decile_from_relative(values)
    out = areas.assign(
        observed_hp_relative=values,
        hp_relative=values,
        imd_score=values,
        hp_equity_decile=ranks,
        hp_decile=ranks,
        imd_decile=ranks,
    )
    record_hp_provenance(
        out,
        note="Pobal HP 2022 Small Area relative index joined via CSO SA_PUB2022.",
        url=POBAL_SA_QUERY,
        grain="small_area",
        missing_note="No Pobal HP 2022 Small Area score matched via CSO SA_PUB2022.",
    )
    return out


def read_ed_income(path: Path) -> pd.DataFrame:
    fields = ["STATISTIC", "TLIST(A1)", "C04167V04938", "UNIT", "VALUE"]
    csv = pd.read_csv(path, usecols=fields, dtype=str)
    median = csv.loc[csv["TLIST(A1)"].eq("2022") & csv["STATISTIC"].isin(_INCOME_CODES)].copy()
    median["ed_guid"] = median["C04167V04938"].str.strip().str.lower()
    if median.empty or not median["UNIT"].eq("€").all() or median["ed_guid"].isna().any():
        raise ValueError("Invalid CSO GPIIA01 2022 income data")
    values = pd.to_numeric(median["VALUE"], errors="coerce")
    median["income_eur"] = values.where(np.isfinite(values) & values.ge(0))
    table = median.pivot(index="ed_guid", columns="STATISTIC", values="income_eur")
    return table.reindex(columns=list(_INCOME_CODES)).rename(columns=_INCOME_CODES)


def attach_ed_income(areas: pd.DataFrame, income: pd.DataFrame) -> pd.DataFrame:
    """Use the publisher's ED GUID, including for multiple Small Areas in an ED."""
    out = areas.copy()
    guid = out["ed_guid"].astype("string").str.strip().str.lower()
    for col in income:
        out[col] = guid.map(income[col])
    return out


def build_ie1_indices(areas: pd.DataFrame) -> pd.DataFrame:
    """Equal-weight percentile composites, frozen on all Republic Small Areas."""
    out = areas.copy()
    composites = {
        "environment_score": ("pm25_ugm3", "no2_ugm3", "no_central_heat_share"),
        "barriers_score": ("renter_share", "persons_per_room", "nearest_stop_m"),
    }
    for target, inputs in composites.items():
        if set(inputs).issubset(out):
            values = out[list(inputs)].replace([np.inf, -np.inf], np.nan)
            out[target] = 100 * values.rank(pct=True).mean(axis=1, skipna=False)
    return out


def _verified_air_quality_source(raw: Path) -> tuple[str | None, dict[str, Path]]:
    from aequitas.ireland.air_quality import find_eea_rimm_rasters
    from aequitas.ireland.download import verified_ie1_file

    rimm = find_eea_rimm_rasters(raw.parent)
    if rimm:
        return "eea_rimm_1km", rimm
    for src_name, prefix in (("eea_interpolated_grid", "eea"), ("epa_geotiff", "epa")):
        pm = verified_ie1_file(raw / f"{prefix}_pm25_2022.tif")
        no = verified_ie1_file(raw / f"{prefix}_no2_2022.tif")
        if pm is not None and no is not None:
            return src_name, {"pm25": pm, "no2": no}
    stations = verified_ie1_file(raw / "airquality_ie_2022_stations.csv")
    if stations is not None:
        return "airquality_ie_stations", {"stations": stations}
    return None, {}


def load_ie1_areas(
    areas: pd.DataFrame, raw_dir: Path, *, refresh_hp: bool = True,
) -> pd.DataFrame:
    """Enrich the normal national Small Area frame from validated IE-1 snapshots."""
    import geopandas as gpd
    from loguru import logger

    from aequitas.ireland.air_quality import (
        AQ_GAP_FILL_FLAG,
        attach_station_zonal_means,
        crosscheck_grid_and_stations,
        nearest_cells_for_gaps,
        read_airquality_stations,
        station_residual_corrections,
        zonal_mean_raster,
    )
    from aequitas.ireland.crime import (
        attach_garda_crime,
        join_station_counts,
        read_cja11,
        read_garda_districts,
    )
    from aequitas.ireland.download import verified_ie1_file, verified_ie1_or_fallback
    from aequitas.ireland.process import load_pobal_hp
    from aequitas.ireland.saps import attach_saps_theme_shares

    raw = raw_dir / "ireland"
    saps = verified_ie1_or_fallback(raw / "saps_2022_ie1.csv", raw / "saps_2022.csv")
    out = attach_saps_theme_shares(
        areas.drop(columns=list(IE1_EXTERNAL_COLUMNS), errors="ignore"), saps
    )

    if "saps_population" not in out:
        out["saps_population"] = np.nan
    observed = areas.get("observed_hp_relative") if not refresh_hp else None
    has_hp_provenance = "hp_relative_reason" in out
    if observed is None and has_hp_provenance and out.attrs.get("ie1_pobal_grain") != "county":
        observed = out.get("hp_relative")
    out["observed_hp_relative"] = np.nan if observed is None else observed
    hp_sa = verified_ie1_file(raw / "pobal_hp_2022_sa.csv") if refresh_hp else None
    if hp_sa is not None and "sa_pub" in out:
        out = attach_pobal_sa(out, read_pobal_sa(hp_sa))
    geo_path = raw / "sa_2022.geojson"
    if not geo_path.exists() or out.empty:
        return build_ie1_indices(out)

    income = verified_ie1_file(raw / "gpiia01.csv")
    cja11 = verified_ie1_file(raw / "cja11.csv")
    garda = verified_ie1_file(raw / "garda_subdistricts.geojson")
    aq_source, aq_files = _verified_air_quality_source(raw)
    pobal = raw / "hp_deprivation_2022.csv"
    if (
        hp_sa is None
        and not pobal.exists()
        and income is None
        and (cja11 is None or garda is None)
        and aq_source is None
    ):
        return build_ie1_indices(out)

    has_crime = cja11 is not None and garda is not None and out["saps_population"].notna().any()
    needs_geometry = has_crime or aq_source is not None
    boundaries = gpd.read_file(
        geo_path,
        columns=["SA_GUID_2022", "SA_PUB2022", "ED_GUID", "ED_ID_STR", "SA_NUTS1"],
        ignore_geometry=not needs_geometry,
    ).rename(columns={"SA_GUID_2022": "sa_code", "ED_GUID": "ed_guid"})
    boundaries = boundaries.loc[boundaries["SA_NUTS1"].eq("IE0")].set_index(
        "sa_code", verify_integrity=True
    )
    out["ed_guid"] = out["sa_code"].map(boundaries["ed_guid"])
    if hp_sa is not None and "sa_pub" not in out:
        out["sa_pub"] = out["sa_code"].map(boundaries["SA_PUB2022"])
        out = attach_pobal_sa(out, read_pobal_sa(hp_sa))
    elif hp_sa is None and pobal.exists() and not has_hp_provenance and observed is None:
        hp = load_pobal_hp(pobal)
        if hp["sa_code"].nunique() > 5000:
            scores = hp.drop_duplicates("sa_code").set_index("sa_code")["hp_relative"]
            out["observed_hp_relative"] = out["sa_code"].map(scores)
        elif "ed_code" in hp:
            codes = out["sa_code"].map(boundaries["ED_ID_STR"]).astype("string").str.zfill(6)
            scores = hp.drop_duplicates("ed_code").set_index("ed_code")["hp_relative"]
            out["observed_hp_relative"] = codes.map(scores)
    if income is not None:
        out = attach_ed_income(out, read_ed_income(income))
    boundaries_df = boundaries.reset_index() if needs_geometry else None
    if has_crime and boundaries_df is not None:
        districts = join_station_counts(read_garda_districts(garda), read_cja11(cja11))
        out = attach_garda_crime(out, boundaries_df, districts)
    if boundaries_df is not None and aq_source in {
        "eea_rimm_1km", "eea_interpolated_grid", "epa_geotiff",
    }:
        sa_for_aq = boundaries_df.loc[boundaries_df["sa_code"].isin(out["sa_code"])]
        out["aq_gap_fill"] = pd.Series(pd.NA, index=out.index, dtype="string")
        for pollutant in ("pm25", "no2"):
            means = zonal_mean_raster(sa_for_aq, aq_files[pollutant])
            gaps = sa_for_aq.loc[means.isna()]
            fill = nearest_cells_for_gaps(gaps, aq_files[pollutant]).dropna()
            means.update(fill)
            out.loc[out["sa_code"].isin(sa_for_aq.loc[fill.index, "sa_code"]), "aq_gap_fill"] = (
                AQ_GAP_FILL_FLAG
            )
            mapped = pd.Series(means.to_numpy(dtype=float), index=sa_for_aq["sa_code"])
            out[f"{pollutant}_ugm3"] = out["sa_code"].map(mapped)
        stations_path = verified_ie1_file(raw / "airquality_ie_2022_stations.csv")
        if stations_path is not None:
            stations = read_airquality_stations(stations_path)
            out = attach_station_zonal_means(
                out,
                sa_for_aq,
                stations,
                target_columns={"pm25": "pm25_station_idw_ugm3", "no2": "no2_station_idw_ugm3"},
            )
            crosscheck = crosscheck_grid_and_stations(out, stations, aq_files)
            out.attrs["air_quality_crosscheck"] = crosscheck
            for scope_name, metrics in crosscheck.items():
                for pol, stats in metrics.items():
                    logger.info(
                        "AQ cross-check ({}, {}): r={}, n={}",
                        scope_name,
                        pol,
                        stats.get("r"),
                        stats.get("n"),
                    )
            if aq_source == "eea_rimm_1km":
                # The matched-station 2022 LOO comparison selected the hybrid for PM2.5
                # and grid alone for NO2. Apply residuals only where the grid has a value.
                corrections = station_residual_corrections(
                    sa_for_aq, stations, aq_files["pm25"], "pm25"
                )
                pm25 = out["pm25_ugm3"]
                offsets = out["sa_code"].map(
                    pd.Series(corrections.to_numpy(), index=sa_for_aq["sa_code"])
                )
                if (pm25.notna() & offsets.notna()).any():
                    out["pm25_ugm3"], n_negative = apply_pm25_residuals(pm25, offsets)
                    out.attrs["pm25_negative_residual_grid_kept"] = n_negative
                    aq_source = "eea_rimm_1km_epa_residual"
        else:
            out["pm25_station_idw_ugm3"] = np.nan
            out["no2_station_idw_ugm3"] = np.nan
        out["air_quality_source"] = aq_source
        out.attrs["air_quality_source"] = aq_source
    elif aq_source == "airquality_ie_stations" and boundaries_df is not None:
        stations = read_airquality_stations(aq_files["stations"])
        out = attach_station_zonal_means(out, boundaries_df, stations)
        out["pm25_station_idw_ugm3"] = out["pm25_ugm3"]
        out["no2_station_idw_ugm3"] = out["no2_ugm3"]
        out["air_quality_source"] = aq_source
        out.attrs["air_quality_source"] = aq_source
    return build_ie1_indices(out)


IE1_EXTERNAL_COLUMNS = (
    "ed_guid",
    "observed_hp_relative",
    *_INCOME_CODES.values(),
    "allocated_incidents",
    "crime_per_1k",
    "pm25_ugm3",
    "no2_ugm3",
    "pm25_station_idw_ugm3",
    "no2_station_idw_ugm3",
    "air_quality_source",
    "aq_gap_fill",
    "environment_score",
    "barriers_score",
)
