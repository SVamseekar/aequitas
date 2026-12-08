"""Ireland sections: unknown Sunday/evening service stays NULL, never 0."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pandas as pd
import pytest

from aequitas.api.services.warehouse import query_sections
from aequitas.ireland.pipeline import _county_fallback_areas
from aequitas.ireland.process import build_ireland_areas
from aequitas.ireland.sections import precompute_ireland
from aequitas.ireland.warehouse import build_ireland_warehouse

EXTRAS = {"hhi": 896.0, "n_agencies": 2, "n_routes": 10, "agencies": []}


def _base() -> pd.DataFrame:
    rows = [
        ("SA001", "cork", "urban", 400, -12.0, 51.90, -8.47),
        ("SA002", "cork", "rural", 300, 4.0, 51.80, -8.90),
        ("SA003", "dublin", "urban", 500, -20.0, 53.35, -6.26),
        ("SA004", "dublin", "urban", 450, 10.0, 53.32, -6.30),
        ("SA005", "kerry", "rural", 200, 6.0, 52.06, -9.51),
        ("SA006", "kerry", "rural", 180, -4.0, 52.10, -9.40),
    ]
    areas = pd.DataFrame(
        [
            {
                "sa_code": sa,
                "name": sa,
                "lat": lat,
                "lon": lon,
                "population": pop,
                "hp_relative": hp,
                "region": region,
                "area_km2": 0.5 if urban == "urban" else 8.0,
            }
            for sa, region, urban, pop, hp, lat, lon in rows
        ]
    )
    stops = pd.DataFrame(
        [
            {"stop_id": "T1", "stop_name": "Cork", "stop_lat": 51.9001, "stop_lon": -8.4701},
            {"stop_id": "T2", "stop_name": "Dublin", "stop_lat": 53.3501, "stop_lon": -6.2601},
        ]
    )
    return build_ireland_areas(areas=areas, stops=stops)


def _with(flag: str, values: list) -> pd.DataFrame:
    areas = _base().copy()
    areas[flag] = pd.array(values, dtype="boolean")
    return areas


def _row(areas: pd.DataFrame, section: str) -> dict:
    rows = precompute_ireland(areas, EXTRAS)
    return next(r for r in rows if r["section_id"] == section and r["region"] == "all" and r["urban_rural"] == "all")


def test_stop_rate_requires_finite_positive_population(tmp_path: Path) -> None:
    areas = pd.DataFrame({
        "sa_code": [f"SA{i:03d}" for i in range(8)],
        "lat": [51.90] * 8,
        "lon": [-8.47] * 7 + [-8.90],
        "population": [0, None, -50, float("inf"), float("-inf"), 500, 1000, 1000],
        "hp_relative": [10, 20, 30, 40, 50, 2, 1, 0],
    })
    stops = pd.DataFrame({"stop_id": ["T1"], "stop_lat": [51.90], "stop_lon": [-8.47]})
    built = build_ireland_areas(areas=areas, stops=stops)

    reasons = [
        "Population is nonpositive.", "Population is missing.", "Population is nonpositive.",
        "Population is not finite.", "Population is not finite.",
    ]
    assert built["stops_per_1k"].iloc[:5].isna().all()
    assert built["stops_per_1k_reason"].iloc[:5].tolist() == reasons
    assert built["stops_per_1k"].iloc[5:].tolist() == [2.0, 1.0, 0.0]
    assert built["stops_per_1k_reason"].iloc[5:].isna().all()

    dest = build_ireland_warehouse(built, tmp_path / "ireland.duckdb")
    with duckdb.connect(str(dest), read_only=True) as db:
        for table in ("lsoa_demographics", "lsoa_service_quality"):
            rows = db.execute(
                f"SELECT stops_per_1k, stops_per_1k_reason FROM {table} ORDER BY sa_code"
            ).fetchall()
            assert rows[:5] == [(None, reason) for reason in reasons]
            assert rows[5:] == [(2.0, None), (1.0, None), (0.0, None)]
        sections = query_sections(db, "correlations", country="ireland")
    correlation = next(
        row["stats"] for row in sections if row["section_id"] == "d1_coverage_deprivation"
    )
    assert correlation["n_observations"] == 3
    assert correlation["r"] == pytest.approx(1.0)
    assert correlation["unavailable"]["stops_per_1k"] == " ".join(sorted(set(reasons)))
    assert _row(built.iloc[:-1], "a8_coverage_prediction")["stats"]["r"] is None


def test_all_null_sunday_is_none_with_reason() -> None:
    row = _row(_with("sunday_desert", [None] * 6), "b3_weekend_penalty")
    st = row["stats"]
    assert st["pct_sunday_deserts"] is None and st["n_sunday_deserts"] is None
    assert st["pct_sunday_desert"] is None and st["n_sunday_desert"] is None
    assert st["unavailable"] is True and "unavailable" in st["reason"].lower()
    assert st["n_observed"] == 0
    assert all(d["value"] is None for d in row["chart_data"]["data"])
    assert "unavailable" in row["narrative"].lower()


def test_all_null_evening_is_none_and_scenario_unknown() -> None:
    areas = _with("evening_isolated", [None] * 6)
    st = _row(areas, "b2_operating_hours")["stats"]
    assert st["pct_evening_isolated"] is None and st["n_evening_isolated"] is None
    assert st["unavailable"] is True and "unavailable" in st["reason"].lower()
    ps2 = _row(areas, "ps2_evening_extension")
    assert ps2["stats"]["scenario"]["population_affected"] is None
    assert "unavailable" in ps2["narrative"].lower()


def test_mixed_sunday_uses_observed_only_and_reports_n() -> None:
    row = _row(_with("sunday_desert", [True, False, None, None, True, None]), "b3_weekend_penalty")
    st = row["stats"]
    assert st["n_observed"] == 3
    assert st["n_sunday_deserts"] == 2
    assert abs(st["pct_sunday_deserts"] - 200 / 3) < 1e-9
    assert st["unavailable"] is False and st["reason"] is None
    assert [d["value"] for d in row["chart_data"]["data"]] == [2, 1]
    assert "of 3 observed" in row["narrative"]


def test_real_zeros_stay_zero() -> None:
    st = _row(_with("sunday_desert", [False] * 6), "b3_weekend_penalty")["stats"]
    assert st["pct_sunday_deserts"] == 0.0 and st["n_sunday_deserts"] == 0
    assert st["n_observed"] == 6 and st["unavailable"] is False
    ps2 = _row(_with("evening_isolated", [False] * 6), "ps2_evening_extension")
    assert ps2["stats"]["scenario"]["population_affected"] == 0.0


@pytest.mark.parametrize("observed", [None, 120])
def test_hp_sections_sum_only_observed_population(observed: int | None) -> None:
    areas = _base().iloc[:3].copy()
    areas["hp_decile"] = 2
    areas["within_400m"] = [True, False, False]
    areas["population"] = pd.array([None, None, observed], dtype="Int64")
    rows = {
        r["section_id"]: r
        for r in precompute_ireland(areas) if r["region"] == r["urban_rural"] == "all"
    }

    poverty = rows["d6_transport_poverty"]
    assert poverty["stats"]["n_sas"] == 2
    assert poverty["stats"]["population"] == observed
    assert "population" in poverty["stats"]["unavailable"]
    if observed is None:
        assert "population is unavailable" in poverty["narrative"].lower()
    disparity = rows["f2_disparity_ratio"]["stats"]
    assert disparity["by_decile"][0]["pct_covered"] == (0.0 if observed is not None else None)
    assert "population" in disparity["unavailable"]


@pytest.mark.parametrize("has_saps", [True, False], ids=["unmatched-saps", "missing-saps"])
def test_county_fallback_publishes_no_small_area_ranks(tmp_path: Path, *, has_saps: bool) -> None:
    hp = pd.DataFrame({"region": ["cork", "cork", "dublin"], "hp_relative": [-14.0, -10.0, 6.0]})
    saps = None
    if has_saps:
        saps = tmp_path / "saps.csv"
        saps.write_text("GUID,T1_1AGETT\nSA001,400\n", encoding="utf-8")
    stops = pd.DataFrame()
    counties = _county_fallback_areas(hp, stops, saps, None)
    built = build_ireland_areas(areas=counties, stops=stops)
    rows = {
        r["section_id"]: r
        for r in precompute_ireland(built) if r["region"] == r["urban_rural"] == "all"
    }

    assert built["population"].isna().all()
    assert built[["hp_decile", "imd_decile", "hp_relative"]].isna().all().all()
    assert built["hp_decile_reason"].str.contains("county", case=False).all()
    assert rows["d6_transport_poverty"]["stats"]["population"] is None
    assert rows["d7_deprivation_urban_rural"]["stats"]["cells"] == {}
    assert rows["g2_anomalies"]["stats"]["n_flagged"] is None
    assert rows["f2_disparity_ratio"]["stats"]["by_decile"] == []
    for sid in (
        "d6_transport_poverty", "d7_deprivation_urban_rural", "g2_anomalies", "f2_disparity_ratio",
    ):
        assert "county" in rows[sid]["stats"]["unavailable"]["hp_decile"].lower()
    coverage = rows["a3_walking_distance"]["stats"]
    assert coverage["pct_covered"] is None and coverage["pop_zero_access"] is None
    assert "population" in coverage["unavailable"]
    ranking = rows["j4_investment_priority"]["stats"]["ranking"]
    assert {r["mean_hp"] for r in ranking} == {-12.0, 6.0}
