"""Tests for economic appraisal."""

from pathlib import Path

import pandas as pd
import pytest

from aequitas.analytics import economic
from aequitas.analytics.economic import pv_annuity

LSOA_ECONOMIC_APPRAISAL = (
    Path(__file__).resolve().parents[2] / "data" / "audit" / "lsoa_economic_appraisal.parquet"
)


def test_pv_annuity():
    # 60-year annuity at 3.5% — Green Book formula
    pv = pv_annuity(annual=1000, rate=0.035, years=60)
    assert 24_000 < pv < 30_000


def test_pv_annuity_zero_rate():
    pv = pv_annuity(annual=1000, rate=0.0, years=10)
    assert pv == 10_000.0


def test_retired_fixed_assumption_models_are_absent() -> None:
    retired = {"compute_bcr", "compute_modal_shift", "compute_investment_gap"}
    assert retired.isdisjoint(vars(economic))


@pytest.mark.skipif(
    not LSOA_ECONOMIC_APPRAISAL.exists(), reason="lsoa_economic_appraisal.parquet not built"
)
def test_bcr_varies_by_region() -> None:
    """BCR must not collapse to two national constants (A14 regression).

    Previously every Urban LSOA had bcr == 1.118252 and every Rural LSOA had
    bcr == 1.324246, because pv_benefits and pv_costs were both proportional
    to annual_additional_trips with a single national trip distance, so the
    annuity factor cancelled. After fixing trip distance to vary by region
    (04a route_geometries.parquet primary_region medians), BCR should vary
    across regions and within each urban/rural class.
    """
    df = pd.read_parquet(LSOA_ECONOMIC_APPRAISAL)
    bcr = df["bcr"].dropna()

    assert bcr.std() > 0.05, f"BCR shows almost no variation (std={bcr.std():.6f})"

    region_means = df.dropna(subset=["bcr"]).groupby("region")["bcr"].mean()
    assert region_means.nunique() > 1, "BCR mean is identical across all regions"
    assert (region_means.max() - region_means.min()) > 0.05


@pytest.mark.skipif(
    not LSOA_ECONOMIC_APPRAISAL.exists(), reason="lsoa_economic_appraisal.parquet not built"
)
def test_bcr_varies_within_urban_rural_class() -> None:
    """BCR must take more than one distinct value within each urban_rural class."""
    df = pd.read_parquet(LSOA_ECONOMIC_APPRAISAL)
    counts = df.dropna(subset=["bcr"]).groupby("urban_rural")["bcr"].nunique()

    assert (counts > 1).all(), f"BCR is constant within at least one area type: {counts.to_dict()}"
