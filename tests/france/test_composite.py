"""France composite score: one evening definition at national and région scope (FR-07c).

England's evening term is 1 - b2 pct_evening_isolated / 100: the unweighted share of
areas with an observed evening flag (warehouse/stats_builders/misc.py). Every France
score path must give the same term for the same IRIS set.
"""

from __future__ import annotations

import pandas as pd
import pytest

from aequitas.analytics.score import terms_from_section_stats
from aequitas.france.pipeline import _score_terms
from aequitas.france.sections import precompute_france

EXTRAS = {"hhi": 896.0, "n_agencies": 2, "n_routes": 10, "agencies": []}

# Large IRIS are evening-isolated, so a population weight would move the term.
ROWS = [
    ("i1", "ile-de-france", 5000, True),
    ("i2", "ile-de-france", 100, False),
    ("i3", "ile-de-france", 100, False),
    ("i4", "occitanie", 4000, True),
    ("i5", "occitanie", 200, False),
    ("i6", "occitanie", 300, None),
]


def _areas() -> pd.DataFrame:
    areas = pd.DataFrame(
        [
            {
                "iris_code": code,
                "region": region,
                "urban_rural": "urban",
                "population": pop,
                "fedi_decile": 1 + i,
                "fedi_score": float(1 + i),
                "within_400m": True,
                "stop_count": 3,
                "stops_per_1k": 5.0 + i,
                "area_km2": 1.0,
                "weekday_trips": 10 * (1 + i),
                "trips_per_capita": 0.1 * (1 + i),
                "sqi": 10.0 * (1 + i),
            }
            for i, (code, region, pop, _) in enumerate(ROWS)
        ]
    )
    areas["evening_isolated"] = pd.array([r[3] for r in ROWS], dtype="boolean")
    return areas


def _section_evening(rows: list[dict], region: str) -> float | None:
    b2 = next(
        r["stats"] for r in rows
        if r["section_id"] == "b2_operating_hours"
        and r["region"] == region
        and r["urban_rural"] == "all"
    )
    terms, _ = terms_from_section_stats(None, b2, None, None)
    return terms["evening_served"]


@pytest.mark.parametrize("region", ["all", "ile-de-france", "occitanie"])
def test_composite_evening_term_agrees_across_scopes(region: str) -> None:
    areas = _areas()
    scoped = areas if region == "all" else areas[areas["region"] == region]
    rows = precompute_france(areas, EXTRAS)
    assert _score_terms(scoped)["evening_served"] == pytest.approx(
        _section_evening(rows, region)
    )


def test_composite_evening_term_is_unweighted_area_share() -> None:
    occ = _areas().query("region == 'occitanie'")
    # Two observed IRIS, one served; the unobserved IRIS is not counted.
    assert _score_terms(occ)["evening_served"] == pytest.approx(0.5)


def test_composite_evening_term_null_when_nothing_observed() -> None:
    areas = _areas()
    areas["evening_isolated"] = pd.array([None] * len(areas), dtype="boolean")
    assert _score_terms(areas)["evening_served"] is None


def test_composite_deprivation_term_is_inverted_as_shared_score() -> None:
    # analytics.score: 0.15 x (1 - |r|); a strong deprivation-service link lowers the score.
    areas = _areas()
    r = areas["fedi_score"].corr(areas["stops_per_1k"])
    d1 = {"r": float(r)}
    shared, _ = terms_from_section_stats(None, None, None, d1)
    assert _score_terms(areas)["deprivation_service"] == pytest.approx(
        shared["deprivation_service"]
    )
    assert _score_terms(areas)["deprivation_service"] == pytest.approx(1.0 - abs(r))
