"""Tests for equity analytics."""

import pytest
import numpy as np
from aequitas.analytics.equity import (
    compute_gini,
    compute_palma_ratio,
    compute_concentration_index,
    compute_vulnerability_index,
    identify_triple_deprived,
)


def test_gini_perfect_equality():
    values = np.ones(100)
    weights = np.ones(100)
    assert compute_gini(values, weights) == pytest.approx(0.0, abs=0.01)


def test_gini_maximum_inequality():
    values = np.zeros(99)
    values = np.append(values, 100.0)
    weights = np.ones(100)
    assert compute_gini(values, weights) > 0.9


def test_wagstaff_four_areas():
    """Four equal populations, deprivation ranks 1 to 4 and service [4, 3, 2, 1].

    Population mid-ranks are 1/8, 3/8, 5/8 and 7/8. Mean service is 5/2.
    Covariance is ((3/2)(-3/8) + (1/2)(-1/8) + (-1/2)(1/8)
    + (-3/2)(3/8)) / 4 = -5/16. CI is 2(-5/16)/(5/2) = -1/4.
    Reversing service reverses the covariance and gives +1/4.
    """
    service = np.array([4, 3, 2, 1])
    rank = np.arange(1, 5)
    population = np.ones(4)
    assert compute_concentration_index(service, rank, population) == pytest.approx(-0.25)
    assert compute_concentration_index(service[::-1], rank, population) == pytest.approx(0.25)
    assert compute_concentration_index(np.ones(4), rank, population) == 0


def test_palma_deprivation_service_shares():
    """Bottom 40 people get 40×2 trips, top 10 get 10×8, so shares divide to 1."""
    assert compute_palma_ratio(
        np.array([8, 2, 100]), np.array([10, 1, 5]), np.array([20, 50, 30])
    ) == pytest.approx(1.0)


@pytest.mark.parametrize(
    "service, rank, population",
    [([], [], []), ([1, 2], [1, 1], [50, 50]), ([0, 2], [1, 10], [40, 60]),
     ([1, np.nan], [1, 10], [40, 60]), ([1, 2], [1, 10], [0, 0])],
    ids=["empty", "no-ranked-groups", "zero-denominator", "missing-service", "no-population"],
)
def test_palma_undefined_is_null(service, rank, population):
    assert compute_palma_ratio(np.array(service), np.array(rank), np.array(population)) is None


def test_palma_zero_and_tied_population():
    rank = np.array([1, 1, 10])
    population = np.array([20, 30, 50])
    service = np.array([1, 3, 0])
    assert compute_palma_ratio(service, rank, population) == 0
    ci = compute_concentration_index(service, rank, population)
    assert ci == pytest.approx(-0.5)
    assert compute_concentration_index(service[::-1], rank[::-1], population[::-1]) == ci


def test_vulnerability_index_range():
    import pandas as pd
    df = pd.DataFrame({
        "imd_score": [80, 10, 50],
        "nocar_pct": [60, 10, 30],
        "elderly_pct": [30, 5, 15],
        "disability_pct": [25, 8, 12],
        "unemployment_rate": [15, 3, 8],
    })
    result = compute_vulnerability_index(df)
    assert result.between(0, 100).all()


def test_triple_deprived_count(master_lsoa_table):
    result = identify_triple_deprived(master_lsoa_table)
    # ST-021: 612 triple-deprived LSOAs (1.8%)
    assert abs(result.sum() - 612) < 50
