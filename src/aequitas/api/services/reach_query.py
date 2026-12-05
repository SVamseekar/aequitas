"""Read precomputed reach Parquet (or warehouse table) for the Access exhibit."""

from __future__ import annotations

from typing import Any

import duckdb
import pandas as pd

from aequitas.analytics.reach import ITL1_NAMES, reach_output_path, summarise_reach
from aequitas.api.models.reach import ReachStatus
from aequitas.core.config import PipelineConfig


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
    if any(fragment in detail for fragment in (
        "missing or differing reference_date",
        "lacks a valid input_fingerprint", "could not be validated against regional fingerprints",
        "could not verify the regional checkpoint files",
    )):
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
            return frame
        unavailable = pd.DataFrame()
        unavailable.attrs["reach_reason"] = reason
        unavailable.attrs["reach_status"] = snapshot_status(reason) or (
            ReachStatus.INVALID_SNAPSHOT if failed_verification else ReachStatus.MISSING_DATA
        )
        return unavailable
    path = reach_output_path(cfg.processed_dir, country=country)
    if path.exists():
        return pd.read_parquet(path)
    if country != "england":
        return pd.DataFrame()
    warehouse = cfg.warehouse_path
    if warehouse.exists():
        con = duckdb.connect(str(warehouse), read_only=True)
        try:
            tables = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
            if "lsoa_reach" in tables:
                return con.execute("SELECT * FROM lsoa_reach").df()
        finally:
            con.close()
    return pd.DataFrame()


def query_reach(
    dest_type: str,
    cutoff: int,
    region: str,
    urban_rural: str,
    country: str = "england",
) -> dict[str, Any]:
    label = _country_label(country)
    df = load_reach_frame(country=country)
    status = df.attrs.get("reach_status") or ReachStatus.MISSING_DATA
    classification_missing = False
    if not df.empty and urban_rural != "all":
        # Join official origin classifications; never silently return all origins.
        bands = load_bands_frame(country=country)
        column = next((c for c in ("urban_rural_norm", "urban_rural") if c in bands.columns), None)
        if column and "lsoa" in bands.columns:
            origins = bands.loc[bands[column].astype(str).str.lower() == urban_rural, "lsoa"]
            df = df[df["lsoa"].isin(origins)]
            status = ReachStatus.EMPTY_SCOPE
        else:
            classification_missing = True
            status = ReachStatus.CLASSIFICATION_UNAVAILABLE
            df = pd.DataFrame()
    if df.empty:
        reason = (
            "Official origin area classification is unavailable for this filter. "
            if classification_missing else df.attrs.get("reach_reason")
        )
        return {
            "status": status,
            "available": False,
            "geographies": [],
            "dest_type": dest_type,
            "cutoff": cutoff,
            "median": None,
            "n_areas": 0,
            "histogram": [],
            "ranked": [],
            "note": reason or (
                "No origins match the selected area classification."
                if status == ReachStatus.EMPTY_SCOPE else
                f"15/30/45 destination counts are not in the {label} pack. "
                "We do not invent them or copy another country's travel times."
            ),
            "region_name": label if region == "all" else region,
        }
    column = f"t_{cutoff}"
    raw_counts = df[column] if column in df else pd.Series(index=df.index, dtype=float)
    counts = pd.to_numeric(raw_counts, errors="coerce")
    in_scope = df["dest_type"].eq(dest_type)
    if region != "all" and "region" in df:
        in_scope &= df["region"].eq(region)
    missing = in_scope & (counts.isna() | counts.isin([float("inf"), float("-inf")]))
    n_missing = int(missing.sum())
    observed = df
    if n_missing or not pd.api.types.is_numeric_dtype(raw_counts):
        observed = df.assign(**{column: counts})
    if n_missing:
        observed = observed.loc[~missing]
    payload = summarise_reach(observed, dest_type=dest_type, cutoff=cutoff, region=region)
    if n_missing:
        payload["status"] = (
            ReachStatus.PARTIAL if payload["available"] else ReachStatus.MISSING_DATA
        )
        payload["note"] = (
            f"Travel counts are unavailable for {n_missing} matching "
            f"{'origin' if n_missing == 1 else 'origins'}."
        )
    else:
        payload["status"] = (
            ReachStatus.AVAILABLE if payload["available"] else ReachStatus.EMPTY_SCOPE
        )
    if country == "england":
        payload["region_name"] = ITL1_NAMES.get(region, "England") if region != "all" else "England"
    else:
        payload["region_name"] = label if region == "all" else region
    return payload


def geographies_with_reach() -> list[str]:
    df = load_reach_frame()
    if df.empty or "region" not in df.columns:
        return []
    return sorted({str(r) for r in df["region"].dropna().unique()})


def load_bands_frame(cfg: PipelineConfig | None = None, country: str = "england") -> pd.DataFrame:
    from aequitas.analytics.bands import bands_output_path

    cfg = cfg or PipelineConfig()
    if country == "ireland":
        ie = cfg.processed_dir / "ireland" / "sa_access_bands.parquet"
        if ie.exists():
            return pd.read_parquet(ie)
        return pd.DataFrame()
    if country == "netherlands" or country == "france":
        return pd.DataFrame()
    path = bands_output_path(cfg.processed_dir)
    if path.exists():
        return pd.read_parquet(path)
    return pd.DataFrame()


def query_bands(region: str, urban_rural: str, country: str = "england") -> dict[str, Any]:
    from aequitas.analytics.bands import summarise_bands

    df = load_bands_frame(country=country)
    if df.empty:
        return {
            "empty": True,
            "empty_reason": (
                "Aequitas service bands are not built for the Netherlands in this checkout. "
                "15/30/45 has not been run. We do not copy another country's bands here."
                if country == "netherlands"
                else (
                    "Aequitas service bands are not built for France in this checkout. "
                    "15/30/45 has not been run. We do not copy another country's bands here."
                    if country == "france"
                    else "Access bands are not built yet — need LSOA demographics."
                )
            ),
            "mode": "service",
            "not_tfl_ptal": True,
            "hansen_available": False,
            "map": {"geography": "region", "data": []},
            "people_by_band_decile": [],
            "band_totals": [],
            "n_areas": 0,
            "people": 0,
            "pct_worst_two": None,
            "narrative": "Access bands are not built yet.",
            "formula": "",
            "geographies_with_times": [],
        }
    payload = summarise_bands(df, region=region, urban_rural=urban_rural)
    if country == "ireland":
        if isinstance(payload.get("map"), dict):
            payload["map"]["geography"] = "ireland_county"
            agg = payload["map"].get("aggregation")
            if isinstance(agg, str):
                payload["map"]["aggregation"] = (
                    agg.replace("ITL1", "County")
                    .replace("LSOAs", "Small Areas")
                    .replace("LAD ", "County ")
                )
        if isinstance(payload.get("map_aggregation"), str):
            payload["map_aggregation"] = (
                payload["map_aggregation"]
                .replace("ITL1", "County")
                .replace("LSOAs", "Small Areas")
                .replace("LAD ", "County ")
            )
        if payload.get("narrative"):
            payload["narrative"] = (
                str(payload["narrative"])
                .replace("LSOAs", "Small Areas")
                .replace("England", "Ireland")
                .replace("official PTAL", "TfL PTAL")
            )
            if "not TfL PTAL" not in payload["narrative"]:
                payload["narrative"] += " Not TfL PTAL."
    return payload
