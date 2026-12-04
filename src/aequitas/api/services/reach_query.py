"""Read precomputed reach Parquet (or warehouse table) for the Access exhibit."""

from __future__ import annotations

from typing import Any

import duckdb
import pandas as pd

from aequitas.analytics.reach import ITL1_NAMES, reach_output_path, summarise_reach
from aequitas.core.config import PipelineConfig


def _country_label(country: str) -> str:
    return {
        "england": "England",
        "ireland": "Ireland",
        "netherlands": "Netherlands",
        "france": "France",
    }.get(country, country)


def load_reach_frame(cfg: PipelineConfig | None = None, country: str = "england") -> pd.DataFrame:
    """Load that country's travel-time parquet only. Never fall through to England."""
    cfg = cfg or PipelineConfig()
    if country == "france":
        from aequitas.france.reach import ReachSnapshotError, load_national_reach, regional_reach_paths

        processed = cfg.processed_dir / country
        try:
            regional = {
                slug: pd.read_parquet(path, columns=["reference_date"])
                for slug, path in regional_reach_paths(processed).items()
            }
            frame, reason = load_national_reach(processed, regional)
        except ReachSnapshotError as error:
            frame, reason = None, str(error)
        except (FileNotFoundError, ValueError):
            frame, reason = None, "France reach could not verify the regional checkpoint files."
        if frame is not None:
            return frame
        unavailable = pd.DataFrame()
        unavailable.attrs["reach_reason"] = reason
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
    classification_missing = False
    if not df.empty and urban_rural != "all":
        # Join official origin classifications; never silently return all origins.
        bands = load_bands_frame(country=country)
        column = next((c for c in ("urban_rural_norm", "urban_rural") if c in bands.columns), None)
        if column and "lsoa" in bands.columns:
            origins = bands.loc[bands[column].astype(str).str.lower() == urban_rural, "lsoa"]
            df = df[df["lsoa"].isin(origins)]
        else:
            classification_missing = True
            df = pd.DataFrame()
    if df.empty:
        reason = (
            "Official origin area classification is unavailable for this filter. "
            if classification_missing else df.attrs.get("reach_reason")
        )
        return {
            "available": False,
            "geographies": [],
            "dest_type": dest_type,
            "cutoff": cutoff,
            "median": None,
            "n_areas": 0,
            "histogram": [],
            "ranked": [],
            "note": reason or (
                f"15/30/45 destination counts are not in the {label} pack. "
                "We do not invent them or copy another country's travel times."
            ),
            "region_name": label if region == "all" else region,
        }
    payload = summarise_reach(df, dest_type=dest_type, cutoff=cutoff, region=region)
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
