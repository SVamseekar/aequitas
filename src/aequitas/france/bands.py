"""France service bands — same assign_service_band, IRIS fields."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pandas as pd
from loguru import logger

from aequitas.analytics.bands import assign_service_band
from aequitas.core.config import PipelineConfig
from aequitas.core.datastore import data_dir
from aequitas.france.destinations import atomic_parquet


def france_service_bands(df: pd.DataFrame) -> pd.DataFrame:
    """Use the joined census population and preserve unavailable source fields."""
    required = {"iris_code", "region", "urban_rural", "population"}
    if missing := required.difference(df.columns):
        raise ValueError(f"France bands missing required IRIS fields: {sorted(missing)}")
    if not df["iris_code"].is_unique or df["iris_code"].isna().any():
        raise ValueError("France bands require one row per IRIS")
    rows = []
    for row in df.itertuples(index=False):
        band, why = assign_service_band(
            stop_count=getattr(row, "stop_count", None),
            no_service=getattr(row, "no_service", None),
            evening_isolated=getattr(row, "evening_isolated", None),
            sunday_desert=getattr(row, "sunday_desert", None),
            sqi=getattr(row, "sqi", None),
        )
        rows.append(
            {
                "lsoa": str(row.iris_code),
                "region": str(row.region),
                "region_code": str(row.region),
                "urban_rural": row.urban_rural if pd.notna(row.urban_rural) else None,
                "population": float(row.population) if pd.notna(row.population) else None,
                "imd_decile": int(d) if pd.notna(d := getattr(row, "fedi_decile", None)) else None,
                "stop_count": int(n) if pd.notna(n := getattr(row, "stop_count", None)) else None,
                "band": band,
                "band_reason": why,
                "scheme": "service",
            }
        )
    out = pd.DataFrame.from_records(
        rows,
        columns=[
            "lsoa", "region", "region_code", "urban_rural", "population", "imd_decile",
            "stop_count", "band", "band_reason", "scheme",
        ],
    )
    for column in ("imd_decile", "stop_count"):
        out[column] = out[column].astype("Int64")
    return out


def write_france_bands(cfg: PipelineConfig | None = None) -> Path | None:
    cfg = cfg or PipelineConfig()
    folder = cfg.processed_dir / "france"
    table = folder / "iris_table_bus.parquet"
    if not table.exists():
        table = folder / "iris_table.parquet"
    warehouse = data_dir(cfg.project_root) / "aequitas_france.duckdb"
    out = None
    if warehouse.is_file():
        with duckdb.connect(str(warehouse), read_only=True) as conn:
            if ("iris_access_bands",) in conn.execute("SHOW TABLES").fetchall():
                out = conn.execute(
                    "SELECT * EXCLUDE (mode) FROM iris_access_bands WHERE mode = 'bus'"
                ).df()
    if out is None:
        if not table.exists():
            logger.info("France IRIS table missing — no bands")
            return None
        out = france_service_bands(pd.read_parquet(table))
    dest = folder / "iris_access_bands.parquet"
    atomic_parquet(out, dest)
    logger.info("France service bands: {} IRIS → {}", len(out), dest)
    return dest
