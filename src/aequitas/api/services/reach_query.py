"""Read precomputed reach Parquet (or warehouse table) for the Access exhibit."""

from __future__ import annotations

from typing import Any

import duckdb
import pandas as pd

from aequitas.analytics.reach import (
    ITL1_NAMES,
    parse_reference_date,
    reach_output_path,
    read_reach_checkpoint,
    summarise_reach,
)
from aequitas.api.models.reach import ReachResult, ReachStatus
from aequitas.core.config import PipelineConfig

_REGIONAL_BANDS = {
    "ireland": ("sa_access_bands.parquet", "ireland_county", "county"),
    "netherlands": ("buurt_access_bands.parquet", "netherlands_provincie", "province"),
    "france": ("iris_access_bands.parquet", "france_region", "region"),
}
_MISSING_POPULATION = "Census population is unavailable for one or more areas in this scope."


def _country_label(country: str) -> str:
    return {
        "england": "England",
        "ireland": "Ireland",
        "netherlands": "Netherlands",
        "france": "France",
    }.get(country, country)


def snapshot_status(reason: str | None) -> ReachStatus | None:
    """Translate diagnostics stored by the regional snapshot verifier."""
    detail = (reason or "").lower()
    if "differing input_fingerprint" in detail:
        return ReachStatus.MIXED_SNAPSHOT
    if any(
        fragment in detail
        for fragment in (
            "missing or differing reference_date",
            "lacks a valid input_fingerprint",
            "could not be validated against regional fingerprints",
            "could not verify the regional checkpoint files",
        )
    ):
        return ReachStatus.INVALID_SNAPSHOT
    return None


def load_reach_frame(cfg: PipelineConfig | None = None, country: str = "england") -> pd.DataFrame:
    """Load that country's travel-time parquet only. Never fall through to England."""
    cfg = cfg or PipelineConfig()
    if country == "france":
        from aequitas.france.reach import (
            ReachSnapshotError,
            load_national_reach,
            regional_reach_paths,
        )

        processed = cfg.processed_dir / country
        failed_verification = False
        try:
            regional = {
                slug: pd.read_parquet(path, columns=["reference_date"])
                for slug, path in regional_reach_paths(processed).items()
            }
            frame, reason = load_national_reach(processed, regional)
        except ReachSnapshotError as error:
            frame, reason = None, str(error)
            failed_verification = True
        except (FileNotFoundError, ValueError):
            frame, reason = None, "France reach could not verify the regional checkpoint files."
        if frame is not None:
            return _verify_reach_snapshot(frame, country)
        status = snapshot_status(reason) or (
            ReachStatus.INVALID_SNAPSHOT
            if reason or failed_verification
            else ReachStatus.MISSING_DATA
        )
        return _unavailable_reach(status, reason)
    path = reach_output_path(cfg.processed_dir, country=country)
    if path.exists():
        checkpoint = read_reach_checkpoint(path)
        if checkpoint.integrity_error is not None:
            return _unavailable_reach(ReachStatus.INVALID_SNAPSHOT, checkpoint.integrity_error)
        return _verify_reach_snapshot(
            checkpoint.frame, country, manifest_date=checkpoint.reference_date
        )
    if country != "england":
        return pd.DataFrame()
    warehouse = cfg.warehouse_path
    if warehouse.exists():
        con = duckdb.connect(str(warehouse), read_only=True)
        try:
            tables = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
            if "lsoa_reach" in tables:
                return _verify_reach_snapshot(con.execute("SELECT * FROM lsoa_reach").df(), country)
        finally:
            con.close()
    return pd.DataFrame()


def _unavailable_reach(status: ReachStatus, reason: str | None) -> pd.DataFrame:
    frame = pd.DataFrame()
    frame.attrs.update(reach_status=status, reach_reason=reason)
    return frame


def _verify_reach_snapshot(
    frame: pd.DataFrame, country: str, *, manifest_date: str | None = None
) -> pd.DataFrame:
    """Require a single routing date before any filtering or aggregation."""
    if frame.empty:
        return frame
    label = _country_label(country)
    if not {"lsoa", "dest_type"} <= set(frame.columns):
        return _unavailable_reach(
            ReachStatus.INVALID_SNAPSHOT,
            f"{label} Reach is missing origin or destination identifiers.",
        )
    dates = (
        frame["reference_date"].dropna().astype(str)
        if "reference_date" in frame
        else pd.Series(dtype=str)
    )
    parsed_dates = {raw: parse_reference_date(raw) for raw in dates.unique()}
    unique_dates = {parsed for parsed in parsed_dates.values() if parsed is not None}
    if manifest_date is not None:
        unique_dates.add(manifest_date)
    if len(unique_dates) > 1:
        return _unavailable_reach(
            ReachStatus.MIXED_SNAPSHOT,
            f"{label} Reach has differing reference_date values in its routing provenance.",
        )
    if None in parsed_dates.values() or (manifest_date is None and len(dates) != len(frame)):
        return _unavailable_reach(
            ReachStatus.INVALID_SNAPSHOT,
            f"{label} Reach has no single reference_date covering every row in the cache.",
        )
    reference_date = unique_dates.pop()
    fingerprint = frame.attrs.get("input_fingerprint")
    if "input_fingerprint" in frame:
        fingerprints = frame["input_fingerprint"].astype("string").str.strip()
        distinct = fingerprints.dropna().unique()
        if len(distinct) > 1:
            return _unavailable_reach(
                ReachStatus.MIXED_SNAPSHOT,
                f"{label} Reach rows have differing input_fingerprint values.",
            )
        if (
            fingerprints.isna().any()
            or len(distinct) != 1
            or not distinct[0]
            or (fingerprint is not None and fingerprint != distinct[0])
        ):
            return _unavailable_reach(
                ReachStatus.INVALID_SNAPSHOT,
                f"{label} Reach rows have missing or inconsistent input_fingerprint values.",
            )
        fingerprint = str(distinct[0])
    if fingerprint is not None and (not isinstance(fingerprint, str) or not fingerprint.strip()):
        return _unavailable_reach(
            ReachStatus.INVALID_SNAPSHOT,
            f"{label} Reach has an invalid input_fingerprint.",
        )
    frame.attrs.update(reference_date=reference_date, input_fingerprint=fingerprint)
    return frame


def query_reach(
    dest_type: str,
    cutoff: int,
    region: str,
    urban_rural: str,
    country: str = "england",
) -> dict[str, Any]:
    """Compatibility for internal consumers of the dictionary payload."""
    result = read_reach(dest_type, cutoff, region, urban_rural, country)
    return result.model_dump(exclude_unset=True)


def read_reach(
    dest_type: str,
    cutoff: int,
    region: str,
    urban_rural: str,
    country: str = "england",
    *,
    mode: str = "bus",
) -> ReachResult:
    label = _country_label(country)
    df = load_reach_frame(country=country) if mode == "bus" else pd.DataFrame()
    status = df.attrs.get("reach_status", ReachStatus.MISSING_DATA)
    reason = df.attrs.get("reach_reason")
    snapshot = {
        key: df.attrs[key]
        for key in ("reference_date", "input_fingerprint")
        if df.attrs.get(key) is not None
    }
    if mode == "all":
        status = ReachStatus.MODE_UNAVAILABLE
        reason = "No travel-time counts are stored for the all-mode selection."
    if not df.empty and region != "all" and "region" not in df:
        df = df.iloc[:0]
        reason = "Origin region identifiers are unavailable for the selected region."
    if not df.empty and urban_rural != "all":
        # Join official origin classifications; never silently return all origins.
        bands = load_bands_frame(country=country)
        column = next((c for c in ("urban_rural_norm", "urban_rural") if c in bands.columns), None)
        if column and "lsoa" in bands.columns:
            classification = bands[column].astype(str).str.strip().str.lower()
            origins = bands.loc[classification == urban_rural, "lsoa"]
            df = df[df["lsoa"].isin(origins)]
            status = ReachStatus.EMPTY_SCOPE
        else:
            status = ReachStatus.CLASSIFICATION_UNAVAILABLE
            reason = "Official origin area classification is unavailable for this filter."
            df = pd.DataFrame()
    if df.empty:
        return ReachResult(
            status=status,
            available=False,
            geographies=[],
            dest_type=dest_type,
            cutoff=cutoff,
            median=None,
            n_areas=0 if status == ReachStatus.EMPTY_SCOPE else None,
            histogram=[],
            ranked=[],
            note=reason
            or (
                "No origins match the selected area classification."
                if status == ReachStatus.EMPTY_SCOPE
                else f"15/30/45 destination counts are unavailable in the {label} pack."
            ),
            region_name=label if region == "all" else region,
            **snapshot,
        )
    column = f"t_{cutoff}"
    raw_counts = df[column] if column in df else pd.Series(index=df.index, dtype=float)
    counts = pd.to_numeric(raw_counts, errors="coerce")
    geography = df if region == "all" else df.loc[df["region"].eq(region)]
    is_destination = df["dest_type"].eq(dest_type)
    in_scope = is_destination if region == "all" else is_destination & df["region"].eq(region)
    invalid = counts.isna() | counts.isin([float("inf"), float("-inf")])
    missing = in_scope & invalid
    n_missing = int(missing.sum())
    observed = df
    if n_missing or not pd.api.types.is_numeric_dtype(raw_counts):
        observed = df.assign(**{column: counts})
    if n_missing:
        observed = observed.loc[~missing]
    payload = summarise_reach(observed, dest_type=dest_type, cutoff=cutoff, region=region)
    payload.update(snapshot)
    if "region" in df:
        payload["geographies"] = sorted(
            {str(code) for code in df.loc[is_destination & ~invalid, "region"].dropna()}
        )
    if n_missing:
        payload["status"] = (
            ReachStatus.PARTIAL if payload["available"] else ReachStatus.MISSING_DATA
        )
        note = (
            f"Travel counts are unavailable for {n_missing} matching "
            f"{'origin' if n_missing == 1 else 'origins'}."
        )
        if "reason" in df:
            reasons = sorted({str(reason).strip() for reason in df.loc[missing, "reason"].dropna()})
            note = " ".join([note, *(reason for reason in reasons if reason)])
        payload["note"] = note
    elif payload["available"]:
        payload["status"] = ReachStatus.AVAILABLE
    elif geography.empty:
        payload.update(
            status=ReachStatus.EMPTY_SCOPE, note="No origins match the selected region and area."
        )
    else:
        payload.update(
            status=ReachStatus.MISSING_DATA,
            note=f"No stored {cutoff}-minute {dest_type} destination counts match this selection.",
        )
    if not payload["available"]:
        payload["n_areas"] = 0 if payload["status"] == ReachStatus.EMPTY_SCOPE else None
    if country == "england":
        payload["region_name"] = ITL1_NAMES.get(region, "England") if region != "all" else "England"
    else:
        payload["region_name"] = label if region == "all" else region
    return ReachResult.model_validate(payload)


def geographies_with_reach() -> list[str]:
    df = load_reach_frame()
    if df.empty or "region" not in df.columns:
        return []
    return sorted({str(r) for r in df["region"].dropna().unique()})


def load_bands_frame(
    cfg: PipelineConfig | None = None, country: str = "england", *, mode: str = "bus"
) -> pd.DataFrame:
    from aequitas.analytics.bands import bands_output_path

    cfg = cfg or PipelineConfig()
    if mode == "all":
        return _load_all_mode_bands(cfg, country)
    regional = _REGIONAL_BANDS.get(country)
    path = (
        cfg.processed_dir / country / regional[0]
        if regional
        else bands_output_path(cfg.processed_dir)
    )
    if path.exists():
        return pd.read_parquet(path)
    return pd.DataFrame()


def _load_all_mode_bands(cfg: PipelineConfig, country: str) -> pd.DataFrame:
    if country == "france":
        from aequitas.france.bands import france_service_bands

        path = cfg.processed_dir / country / "iris_table_all.parquet"
        return france_service_bands(pd.read_parquet(path)) if path.is_file() else pd.DataFrame()
    if country != "netherlands":
        return pd.DataFrame()

    from aequitas.analytics.bands import assign_service_band

    path = cfg.processed_dir / country / "buurt_table_all.parquet"
    if not path.is_file():
        return pd.DataFrame()
    areas = pd.read_parquet(path).rename(columns={"buurt_code": "lsoa"})
    if "ses_decile" in areas:
        areas["imd_decile"] = areas["ses_decile"]
    if areas.empty:
        return areas
    classifications = [
        assign_service_band(
            stop_count=getattr(row, "stop_count", None),
            no_service=getattr(row, "no_service", None),
            evening_isolated=getattr(row, "evening_isolated", None),
            sunday_desert=getattr(row, "sunday_desert", None),
            sqi=getattr(row, "sqi", None),
        )
        for row in areas.itertuples(index=False)
    ]
    bands, reasons = zip(*classifications, strict=True)
    return areas.assign(
        region_code=areas["region"], band=bands, band_reason=reasons, scheme="service"
    )


def _regional_band_map(
    areas: pd.DataFrame,
    geography: str,
    level: str,
    population_reason: str,
) -> dict[str, Any]:
    rows = []
    if not areas.empty and {"region", "population", "band"}.issubset(areas.columns):
        for code, group in areas.groupby("region"):
            if str(code).strip().casefold() in {"unknown", "nan", "none", ""}:
                continue
            known = group.loc[group["band"] > 0]
            population = _population(known)
            people = population.sum(min_count=1)
            values: dict[str, float | str | None] = {"value": None, "people": None}
            if population.isna().any():
                values["value_reason"] = population_reason
            elif pd.isna(people) or people <= 0:
                values["value_reason"] = "No classified population is stored for this share."
            else:
                worst = population.loc[known["band"] <= 2].sum()
                values.update(value=round(float(100 * worst / people), 1), people=float(people))
            rows.append(
                {
                    "area_code": str(code),
                    "area_name": str(code).replace("-", " ").title(),
                    **values,
                }
            )
    return {
        "geography": geography,
        "data": rows,
        "metric_label": "% of people in bands 1–2",
        "aggregation": f"Share of the classified population in bands 1–2 by {level}.",
    }


def _band_population(payload: dict[str, Any], areas: pd.DataFrame, population_reason: str) -> None:
    """Keep counts and unlinked ranks even when the population measure is missing."""
    from aequitas.analytics.bands import _decile_series

    if areas.empty:
        return
    population = _population(areas)
    ranks = _decile_series(areas)
    work = areas.assign(population=population, decile=ranks.where(ranks.between(1, 10)))

    def people(group: pd.DataFrame) -> dict[str, str | float | None]:
        if group["population"].isna().any():
            return {"people": None, "people_reason": population_reason}
        return {"people": float(group["population"].sum())}

    payload.update(people(work))
    payload["people_by_band_decile"] = [
        {
            "band": int(band),
            "imd_decile": None if pd.isna(decile) else int(decile),
            "n_areas": int(group["lsoa"].nunique()),
            **people(group),
        }
        for (band, decile), group in work.groupby(["band", "decile"], dropna=False)
    ]
    for band, group in work.groupby("band"):
        total = next(row for row in payload["band_totals"] if row["band"] == band)
        total.update(people(group))

    if work.loc[work["band"] > 0, "population"].isna().any():
        payload["pct_worst_two"] = None
        payload["pct_worst_two_reason"] = population_reason
        payload["narrative"] = population_reason


def _population(areas: pd.DataFrame) -> pd.Series:
    values = areas.get("population", pd.Series(index=areas.index, dtype=float))
    return pd.to_numeric(values, errors="coerce").replace(
        [float("inf"), -float("inf")], float("nan")
    )


def _band_population_reason(areas: pd.DataFrame, country: str) -> str:
    if country == "netherlands" and not areas.empty:
        from aequitas.netherlands.pipeline import check_population_conservation

        try:
            check_population_conservation(float(_population(areas).sum()))
        except RuntimeError:
            return (
                "Stored Dutch band populations failed the national population conservation check."
            )
    return _MISSING_POPULATION


def query_bands(
    region: str, urban_rural: str, country: str = "england", *, mode: str = "bus"
) -> dict[str, Any]:
    from aequitas.analytics.bands import (
        _is_unknown_region,
        filter_bands,
        repair_region_labels,
        summarise_bands,
    )

    df = load_bands_frame(country=country, mode=mode)
    label = _country_label(country)
    london_rural = country == "england" and (region, urban_rural) == ("E12000007", "rural")
    if df.empty and not london_rural:
        return {
            "empty": True,
            "empty_reason": (
                f"All-mode service band classifications are unavailable in the {label} pack."
                if mode == "all"
                else f"Service band classifications are unavailable in the {label} pack."
            ),
            "mode": "service",
            "not_tfl_ptal": True,
            "hansen_available": False,
            "map": {"geography": "region", "data": []},
            "people_by_band_decile": [],
            "band_totals": [],
            "n_areas": 0,
            "people": None,
            "pct_worst_two": None,
            "narrative": "Access bands are not built yet.",
            "formula": "",
            "geographies_with_times": [],
        }
    population_reason = _band_population_reason(df, country)
    df = df.assign(population=_population(df) if population_reason == _MISSING_POPULATION else None)
    regional = _REGIONAL_BANDS.get(country)
    if regional and "region" in df:
        region_codes = df["region"].astype(str).str.strip().str.casefold()
        df = df.assign(region=df["region"].mask(region_codes.eq("unknown"), "Unknown"))
    payload = summarise_bands(df, region=region, urban_rural=urban_rural)
    if payload["empty"]:
        payload["people"] = None
        return payload
    areas = filter_bands(repair_region_labels(df), region=region, urban_rural=urban_rural)
    _band_population(payload, areas, population_reason)
    # A stop in an area is not a distance observation for its residents.
    area_stop_share = payload["coverage_400m_share"]
    payload["coverage_400m_share"] = None
    stop_counts = pd.to_numeric(
        areas.get("stop_count", pd.Series(index=areas.index, dtype=float)), errors="coerce"
    )
    if areas["population"].isna().any():
        payload.update(
            population_with_area_stop_share=None, population_with_area_stop_reason=population_reason
        )
    elif (
        area_stop_share is None
        or stop_counts.isna().any()
        or not stop_counts.between(0, float("inf"), inclusive="left").all()
    ):
        payload.update(
            population_with_area_stop_share=None,
            population_with_area_stop_reason="Complete population and stop counts are required.",
        )
    else:
        payload["population_with_area_stop_share"] = area_stop_share
    if regional:
        _, geography, level = regional
        payload["map"] = _regional_band_map(areas, geography, level, population_reason)
        payload["map_aggregation"] = payload["map"]["aggregation"]
        if not payload["empty"] and not payload.get("pct_worst_two_reason"):
            payload["narrative"] = (
                f"Stored service bands for the selected {label} scope. "
                "Band 0 identifies areas without a classification."
            )
    else:
        _mask_unweighted_bands(payload["map"], areas, population_reason)
    if payload.get("unmatched_areas") and "region" in areas:
        unmatched = areas.loc[_is_unknown_region(areas["region"])]
        missing_population = unmatched["population"].isna().any()
        if missing_population:
            payload["unmatched_people"] = None
        if regional or missing_population:
            level = regional[2] if regional else "ITL1 region"
            note = (
                f"{payload['unmatched_areas']:,} areas have no linked {level} "
                "and are excluded from the map."
            )
            payload["unmatched_note"] = (
                f"{note} {population_reason}" if missing_population else note
            )
    return payload


def _mask_unweighted_bands(
    band_map: dict[str, Any], areas: pd.DataFrame, population_reason: str
) -> None:
    key = "lad_cd" if band_map["geography"] == "lad" else "region_code"
    if key not in areas:
        return
    groups = areas.loc[areas["band"] > 0].groupby(key)["population"]
    reasons = {}
    for code, population in groups:
        if population.isna().any():
            reasons[str(code)] = population_reason
        elif population.sum() <= 0:
            reasons[str(code)] = "There is no classified population for this map value."
    for row in band_map["data"]:
        if reason := reasons.get(row["area_code"]):
            row.update(value=None, people=None, value_reason=reason, why=reason, hover=reason)
            for field in ("pct_worst_two", "modal_band"):
                row.pop(field, None)
