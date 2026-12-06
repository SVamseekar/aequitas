"""NL sections: unknown Sunday/evening service stays NULL, never 0."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pandas as pd
import pytest

from aequitas.api.services.warehouse import query_sections
from aequitas.netherlands.constants import PROVINCE_NAME_BY_SLUG
from aequitas.netherlands.process import build_nl_areas, ses_decile_from_score
from aequitas.netherlands.sections import precompute_netherlands
from aequitas.netherlands.warehouse import build_netherlands_warehouse

EXTRAS = {"mode": "bus", "hhi": 1333.0, "n_agencies": 26, "n_routes": 3047, "agencies": [], "stops_per_route": [5, 10, 20]}


def _toy_areas() -> pd.DataFrame:
    rows = []
    i = 0
    for slug in PROVINCE_NAME_BY_SLUG:
        for ur, sted in (("urban", 2), ("rural", 5)):
            for _ in range(4):
                i += 1
                rows.append(
                    {
                        "buurt_code": f"BU{i:08d}",
                        "name": f"b{i}",
                        "lat": 52.0,
                        "lon": 5.0,
                        "population": 1000 + i,
                        "region": slug,
                        "urban_rural": ur,
                        "stedelijkheid": sted,
                        "ses_score": float((i % 10) - 5),
                        "within_400m": i % 3 != 0,
                        "sqi": 40.0 + (i % 20),
                        "stop_count": 2,
                        "weekday_trips": 10,
                        "trips_per_capita": 0.1,
                        "stops_per_1k": 1.5,
                        "area_km2": 2.0,
                    }
                )
    df = pd.DataFrame(rows)
    df["ses_decile"] = ses_decile_from_score(df["ses_score"])
    return df


def _with(flag: str, fn) -> pd.DataFrame:
    areas = _toy_areas()
    areas[flag] = pd.array([fn(i) for i in range(len(areas))], dtype="boolean")
    return areas


def _row(areas: pd.DataFrame, section: str) -> dict:
    rows = precompute_netherlands(areas, EXTRAS)
    return next(r for r in rows if r["section_id"] == section and r["region"] == "all" and r["urban_rural"] == "all")


def test_stop_rate_requires_finite_positive_population(tmp_path: Path) -> None:
    areas = pd.DataFrame({
        "buurt_code": [f"BU{i:08d}" for i in range(8)],
        "lat": [52.0] * 8,
        "lon": [5.0] * 7 + [5.1],
        "population": [0, None, -50, float("inf"), float("-inf"), 500, 1000, 1000],
        "ses_score": [10, 20, 30, 40, 50, 2, 1, 0],
        "stedelijkheid": [2] * 8,
    })
    stops = pd.DataFrame({"stop_id": ["S1"], "stop_lat": [52.0], "stop_lon": [5.0]})
    built = build_nl_areas(areas=areas, stops=stops)

    reasons = [
        "Population is nonpositive.", "Population is missing.", "Population is nonpositive.",
        "Population is not finite.", "Population is not finite.",
    ]
    assert built["stops_per_1k"].iloc[:5].isna().all()
    assert built["stops_per_1k_reason"].iloc[:5].tolist() == reasons
    assert built["stops_per_1k"].iloc[5:].tolist() == [2.0, 1.0, 0.0]
    assert built["stops_per_1k_reason"].iloc[5:].isna().all()

    dest = build_netherlands_warehouse({"bus": built}, tmp_path / "netherlands.duckdb")
    with duckdb.connect(str(dest), read_only=True) as db:
        for table in ("lsoa_demographics", "lsoa_service_quality"):
            rows = db.execute(
                f"SELECT stops_per_1k, stops_per_1k_reason FROM {table} ORDER BY buurt_code"
            ).fetchall()
            assert rows[:5] == [(None, reason) for reason in reasons]
            assert rows[5:] == [(2.0, None), (1.0, None), (0.0, None)]
        sections = query_sections(db, "correlations", country="netherlands")
    correlation = next(
        row["stats"] for row in sections if row["section_id"] == "d1_coverage_deprivation"
    )
    assert correlation["n_observations"] == 3
    assert correlation["r"] == pytest.approx(1.0)
    assert correlation["unavailable"]["stops_per_1k"] == " ".join(sorted(set(reasons)))
    assert _row(built.iloc[:-1], "a8_coverage_prediction")["stats"]["r"] is None


def test_all_null_sunday_is_none_with_reason() -> None:
    row = _row(_with("sunday_desert", lambda i: None), "b3_weekend_penalty")
    st = row["stats"]
    assert st["pct_sunday_deserts"] is None and st["n_sunday_deserts"] is None
    assert st["pct_sunday_desert"] is None and st["n_sunday_desert"] is None
    assert st["unavailable"] is True and "unavailable" in st["reason"].lower()
    assert st["n_observed"] == 0
    assert all(d["value"] is None for d in row["chart_data"]["data"])
    assert "unavailable" in row["narrative"].lower()


def test_all_null_evening_is_none_and_scenario_unknown() -> None:
    areas = _with("evening_isolated", lambda i: None)
    row = _row(areas, "b2_operating_hours")
    assert row["stats"]["pct_evening_isolated"] is None and row["stats"]["n_evening_isolated"] is None
    assert row["stats"]["unavailable"] is True
    assert all(d["value"] is None for d in row["chart_data"]["data"])
    ps2 = _row(areas, "ps2_evening_extension")
    assert ps2["stats"]["scenario"]["population_affected"] is None
    assert "unavailable" in ps2["narrative"].lower()


def test_mixed_sunday_uses_observed_only_and_reports_n() -> None:
    areas = _with("sunday_desert", lambda i: None if i % 2 else (i % 4 == 0))
    n_obs = int(areas["sunday_desert"].notna().sum())
    n_true = int(areas["sunday_desert"].sum())
    st = _row(areas, "b3_weekend_penalty")["stats"]
    assert 0 < n_obs < len(areas)
    assert st["n_observed"] == n_obs
    assert st["n_sunday_deserts"] == n_true
    assert abs(st["pct_sunday_deserts"] - n_true / n_obs * 100) < 1e-9
    assert st["unavailable"] is False


def test_real_zeros_stay_zero() -> None:
    st = _row(_with("sunday_desert", lambda i: False), "b3_weekend_penalty")["stats"]
    assert st["pct_sunday_deserts"] == 0.0 and st["n_sunday_deserts"] == 0
    ps2 = _row(_with("evening_isolated", lambda i: False), "ps2_evening_extension")
    assert ps2["stats"]["scenario"]["population_affected"] == 0.0


def test_corr_finding_keeps_pre_precision_display() -> None:
    from aequitas.netherlands.sections import _corr_finding

    text = _corr_finding(
        {
            "x_label": "SES-WOA",
            "y_label": "Stops per 1,000",
            "r": 0.10046,
            "p_value": 0.0009999,
            "n": 500,
            "strength": "negligible",
        },
        "the Netherlands",
    )
    assert "r = 0.101" in text
    assert "p = 0.001" in text


def test_corr_finding_strength_matches_displayed_three_decimal_r() -> None:
    from aequitas.netherlands.sections import _corr_finding

    for r_val in (0.29996, 0.2996):
        text = _corr_finding(
            {
                "x_label": "SES-WOA",
                "y_label": "Stops per 1,000",
                "r": r_val,
                "p_value": 0.002,
                "n": 500,
                "strength": "negligible",
            },
            "the Netherlands",
        )
        assert "r = 0.300" in text
        assert ", weak)" in text
        assert "negligible" not in text


def test_netherlands_hhi_narrative_matches_one_decimal_display() -> None:
    rows = precompute_netherlands(_with("sunday_desert", lambda i: False), extras={**EXTRAS, "hhi": 1500.4})
    by_id = {row["section_id"]: row for row in rows if row["region"] == "all" and row["urban_rural"] == "all"}
    assert "1,500.4" in by_id["c3_operator_hhi"]["narrative"]
    assert "1,500.4" in by_id["bsa2_operator_concentration"]["narrative"]
