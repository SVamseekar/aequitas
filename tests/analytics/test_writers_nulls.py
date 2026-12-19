"""Gini is computed over observed trips_per_capita only; unknown is NULL, never a 0-trip area."""

from pathlib import Path

import numpy as np
import pandas as pd

from aequitas.analytics.equity import compute_gini
from aequitas.analytics.writers import write_equity_metrics
from aequitas.core.config import PipelineConfig

N = 40


def _write(tmp_path: Path, trips: list[float]) -> pd.DataFrame:
    processed, audit = tmp_path / "processed", tmp_path / "audit"
    processed.mkdir()
    audit.mkdir()
    codes = [f"E{i:08d}" for i in range(N)]
    pd.DataFrame(
        {
            "lsoa_code": codes,
            "population": [1000] * N,
            "imd_score": list(range(N)),
            "imd_rank": list(range(1, N + 1)),
            "imd_decile": [(i % 10) + 1 for i in range(N)],
            "nocar_pct": [10.0] * N,
            "elderly_pct": [15.0] * N,
            "disability_pct": [8.0] * N,
            "unemployment_rate": [5.0] * N,
        }
    ).to_parquet(processed / "master_lsoa_table.parquet", index=False)
    pd.DataFrame({"lsoa_code": codes, "trips_per_capita": trips}).to_parquet(
        processed / "lsoa_service_quality.parquet", index=False
    )
    write_equity_metrics(PipelineConfig(processed_dir=processed, audit_dir=audit))
    return pd.read_parquet(processed / "lsoa_equity_metrics.parquet")


def test_gini_ignores_unobserved_areas(tmp_path: Path) -> None:
    trips = [float(i + 1) if i % 2 == 0 else float("nan") for i in range(N)]
    out = _write(tmp_path, trips)
    observed = np.array([t for t in trips if t == t])
    expected = round(compute_gini(observed, np.full(len(observed), 1000.0)), 4)
    assert float(out["gini"].iloc[0]) == expected  # not the Gini with NaN areas counted as 0 trips
    zero_filled = round(compute_gini(np.nan_to_num(np.array(trips)), np.full(N, 1000.0)), 4)
    assert expected != zero_filled


def test_gini_is_null_when_nothing_observed(tmp_path: Path) -> None:
    out = _write(tmp_path, [float("nan")] * N)
    assert out["gini"].isna().all()


def test_gini_zero_when_all_observed_have_zero_trips(tmp_path: Path) -> None:
    out = _write(tmp_path, [0.0] * N)
    assert float(out["gini"].iloc[0]) == 0.0  # perfect equality, not NULL
