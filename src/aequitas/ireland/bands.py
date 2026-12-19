"""Ireland service bands — same assign_service_band as England, Irish fields."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
from loguru import logger

from aequitas.analytics.bands import assign_service_band
from aequitas.core.config import PipelineConfig
from aequitas.ireland.demographics import HP_PROVENANCE_COLUMNS, HP_RANK_UNAVAILABLE


def write_ireland_bands(cfg: PipelineConfig | None = None) -> Path | None:
    cfg = cfg or PipelineConfig()
    table = cfg.processed_dir / "ireland" / "sa_table.parquet"
    if not table.exists():
        logger.info("Ireland SA table missing — no bands")
        return None
    df = pd.read_parquet(table)
    rows = []
    for row in df.itertuples(index=False):
        stop_count = getattr(row, "stop_count", None)
        band, why = assign_service_band(
            stop_count=stop_count,
            no_service=getattr(row, "no_service", None),
            evening_isolated=getattr(row, "evening_isolated", None),
            sunday_desert=getattr(row, "sunday_desert", None),
            sqi=getattr(row, "sqi", None),
        )
        rows.append(
            {
                "lsoa": str(row.sa_code),
                "region": str(row.region),
                "region_code": str(row.region),
                "urban_rural": str(getattr(row, "urban_rural", "all")),
                "population": float(row.population),
                "stop_count": int(stop_count) if pd.notna(stop_count) else None,
                "band": band,
                "band_reason": why,
                "scheme": "service",
            }
        )
    out = pd.DataFrame(rows)
    deciles = df.get("hp_decile", pd.Series(index=df.index, dtype="Int64"))
    out["imd_decile"] = deciles.astype("Int64").array
    for column in HP_PROVENANCE_COLUMNS:
        if column in df:
            out[column] = df[column].array
    if "hp_decile_reason" not in out and out["imd_decile"].isna().any():
        reasons = pd.Series(HP_RANK_UNAVAILABLE, index=out.index, dtype="string")
        out["hp_decile_reason"] = reasons.where(out["imd_decile"].isna())
    for key in ("hp_join", "hp_url", "ie1_pobal_grain"):
        if key in df.attrs:
            out.attrs[key] = df.attrs[key]
    dest = cfg.processed_dir / "ireland" / "sa_access_bands.parquet"
    dest.parent.mkdir(parents=True, exist_ok=True)
    out.to_parquet(dest, index=False)
    logger.info("Ireland service bands: {} SAs → {}", len(out), dest)
    return dest
