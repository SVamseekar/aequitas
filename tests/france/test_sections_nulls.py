"""France sections: unknown Sunday/evening service stays NULL, never 0 (domain rule null != 0)."""

from __future__ import annotations

import re

import pandas as pd
import pytest

from aequitas.france.sections import precompute_france
from aequitas.verify.compare import ChartDataMetric
from aequitas.verify.france.routes import SECTION_METRICS as ROUTE_METRICS

EXTRAS = {"hhi": 896.0, "n_agencies": 2, "n_routes": 10, "agencies": []}


def _base() -> pd.DataFrame:
    rows = [
        ("i1", "bretagne", "urban", 400, 2, True),
        ("i2", "bretagne", "rural", 300, 8, True),
        ("i3", "occitanie", "urban", 500, 1, True),
        ("i4", "occitanie", "urban", 450, 3, True),
        ("i5", "normandie", "rural", 200, 9, False),
        ("i6", "normandie", "rural", 180, 5, True),
    ]
    return pd.DataFrame(
        [
            {
                "iris_code": code,
                "region": region,
                "urban_rural": ur,
                "population": pop,
                "fedi_decile": dec,
                "fedi_score": float(dec),
                "within_400m": cov,
                "stop_count": 3,
                "stops_per_1k": 5.0 + dec,
                "area_km2": 1.0,
                "weekday_trips": 10 * dec,
                "trips_per_capita": 0.1 * dec,
                "sqi": 10.0 * dec,
            }
            for code, region, ur, pop, dec, cov in rows
        ]
    )


def _with(flag: str, values: list) -> pd.DataFrame:
    areas = _base()
    areas[flag] = pd.array(values, dtype="boolean")
    return areas


def _row(areas: pd.DataFrame, section: str) -> dict:
    rows = precompute_france(areas, EXTRAS)
    return next(
        r for r in rows
        if r["section_id"] == section and r["region"] == "all" and r["urban_rural"] == "all"
    )


def test_all_null_sunday_is_none_with_reason() -> None:
    row = _row(_with("sunday_desert", [None] * 6), "b3_weekend_penalty")
    st = row["stats"]
    assert st["pct_sunday_deserts"] is None and st["pct_sunday_desert"] is None
    assert st["n_observed"] == 0 and st["unavailable"] is True
    assert "unavailable" in st["reason"].lower()
    assert all(d["value"] is None for d in row["chart_data"]["data"])
    assert "unavailable" in row["narrative"].lower()


def test_all_null_evening_is_none_and_scenario_unknown() -> None:
    areas = _with("evening_isolated", [None] * 6)
    st = _row(areas, "b2_operating_hours")["stats"]
    assert st["pct_evening_isolated"] is None and st["unavailable"] is True
    ps2 = _row(areas, "ps2_evening_extension")
    assert ps2["stats"]["scenario"]["population_affected"] is None
    assert "unavailable" in ps2["narrative"].lower()


@pytest.mark.parametrize("dtype", ["float64", "Float64"])
def test_all_null_sqi_is_unavailable_across_the_bundle(dtype: str) -> None:
    areas = _base()
    areas["sqi"] = pd.Series(None, index=areas.index, dtype=dtype)
    rows = precompute_france(areas, EXTRAS)
    assert all(not re.search(r"\bnan\b", row["narrative"], re.IGNORECASE) for row in rows)
    for row in rows:
        if row["section_id"] == "b1_frequency" and row["chart_data"]:
            assert row["stats"]["national_avg"] is None
            assert row["stats"]["value"] is None
            assert all(region["value"] is None for region in row["stats"]["by_région"])
            if row["chart_data"].get("empty_reason"):
                assert "No IRIS input" in row["narrative"]
            else:
                assert all(bar["value"] is None for bar in row["chart_data"]["data"])
                assert "is unavailable" in row["narrative"]


def test_empty_service_percentages_are_none() -> None:
    areas = _base().iloc[:0]
    evening = _row(areas, "b2_operating_hours")["stats"]
    sunday = _row(areas, "b3_weekend_penalty")["stats"]
    assert evening["pct_evening_isolated"] is None
    assert sunday["pct_sunday_deserts"] is None
    assert sunday["pct_sunday_desert"] is None


def test_mixed_flags_use_observed_denominator_only() -> None:
    row = _row(_with("sunday_desert", [True, False, None, None, True, None]), "b3_weekend_penalty")
    st = row["stats"]
    assert st["n_observed"] == 3 and st["n_sunday_deserts"] == 2
    assert abs(st["pct_sunday_deserts"] - 200 / 3) < 1e-9  # not 2/6
    # per-région %: bretagne 1/2 observed, normandie 1/1, occitanie nothing observed -> None, not 0
    assert [d["value"] for d in row["chart_data"]["data"]] == [50.0, 100.0, None]
    assert "of 3 observed" in row["narrative"]


def test_real_zeros_stay_zero() -> None:
    st = _row(_with("sunday_desert", [False] * 6), "b3_weekend_penalty")["stats"]
    assert st["pct_sunday_deserts"] == 0.0 and st["n_observed"] == 6 and st["unavailable"] is False
    ps2 = _row(_with("evening_isolated", [False] * 6), "ps2_evening_extension")
    assert ps2["stats"]["scenario"]["population_affected"] == 0.0


def test_bcr_unavailable_exhibit_does_not_show_stop_proximity() -> None:
    row = _row(_base(), "j2_bcr")
    assert row["stats"]["bcr"] is None
    assert row["chart_data"]["empty_reason"].startswith("Appraisal unavailable:")
    assert row["stats"]["reason"] in row["chart_data"]["empty_reason"]
    assert "400 m" not in str(row["chart_data"])


def test_scoped_heatmap_and_frequency_explain_null_cells_and_rows() -> None:
    areas = _base()
    areas.loc[areas["region"].eq("occitanie"), "sqi"] = None
    rows = precompute_france(areas, EXTRAS)
    urban = {
        row["section_id"]: row for row in rows
        if row["region"] == "all" and row["urban_rural"] == "urban"
    }
    heat = urban["d7_deprivation_urban_rural"]["chart_data"]
    assert heat["values"][0] == [100.0, None]
    assert heat["unavailable"]["values"]
    frequency = urban["b1_frequency"]["stats"]
    assert {row["name"]: row["value"] for row in frequency["by_région"]} == {
        "Bretagne": 20.0, "Occitanie": None
    }
    assert frequency["unavailable"]["by_région"]
    assert "value" not in frequency["unavailable"]


def test_all_null_heatmap_keeps_the_reference_matrix_and_its_reason() -> None:
    heat = _row(_base().assign(within_400m=None), "d7_deprivation_urban_rural")["chart_data"]
    assert heat["values"] == [[None, None]] * 10
    assert heat["empty_reason"] == heat["unavailable"]["values"]


def test_small_scope_gini_has_field_reasons() -> None:
    rows = precompute_france(_base(), EXTRAS)
    for row in rows:
        if row["section_id"] in ("a4_coverage_equity", "f1_gini"):
            stats = row["stats"]
            assert stats["gini"] is None
            assert stats["unavailable"]["gini"]


@pytest.mark.parametrize("region", ["all", "corse"])
def test_unavailable_route_sections_publish_reference_fields_with_reasons(region: str) -> None:
    rows = {
        row["section_id"]: row for row in precompute_france(_base(), EXTRAS)
        if row["region"] == region and row["urban_rural"] == "all"
    }
    for metric in ROUTE_METRICS:
        if region != "all" and all(scope.region == "all" for scope in metric.scopes):
            continue
        field = metric.json_path.removeprefix("$.")
        key = "chart_data" if isinstance(metric, ChartDataMetric) else "stats"
        payload = rows[metric.section_id][key]
        assert payload[field] is None
        assert payload["unavailable"][field]


@pytest.fixture(scope="module")
def correlation_and_policy_scopes() -> dict[tuple[str, str], dict]:
    areas = _base().assign(
        com=["01001", "01002", "01003", "01004", "01005", "01006"],
        hlm_share=[0.1, 0.2, None, None, None, None],
        pm25_ug_m3=[5, 6, None, None, None, None],
        pm25_commune_code=["01001", "01002", "01003", "01004", "01005", "01006"],
    )
    source = {"name": "INERIS", "year": 2024, "resolution": "commune"}
    rows = precompute_france(areas, {**EXTRAS, "pm25_source": source})
    return {
        (row["region"], row["section_id"]): row["stats"]
        for row in rows if row["urban_rural"] == "all"
    }


@pytest.mark.parametrize("region", ["all", "corse"])
@pytest.mark.parametrize(("section", "nested", "field"), [
    ("d9d_environment_access", None, "r"),
    ("d9e_barriers_access", "social_housing", "r"),
    ("ps1_freq_restoration", "scenario", "annual_additional_trips"),
    ("ps1_freq_restoration", "scenario", "co2_saving_t_yr"),
    ("bsa3_tier_distribution", None, "top_score"),
])
def test_france_correlation_and_policy_nulls_have_field_reasons(
    correlation_and_policy_scopes: dict[tuple[str, str], dict],
    region: str,
    section: str,
    nested: str | None,
    field: str,
) -> None:
    stats = correlation_and_policy_scopes[region, section]
    if nested:
        stats = stats[nested]
    assert stats[field] is None
    assert stats["unavailable"][field]


def test_empty_france_scope_keeps_all_correlation_fields(
    correlation_and_policy_scopes: dict[tuple[str, str], dict],
) -> None:
    from aequitas.france.demographics import CORRELATIONS

    for section in (*CORRELATIONS, "b5_frequency_deprivation", "c5_length_vs_frequency"):
        stats = correlation_and_policy_scopes["corse", section]
        if section != "c5_length_vs_frequency":
            assert stats["n"] == 0, section
        assert stats["r"] is None, section
        assert stats["unavailable"]["r"], section
    assert correlation_and_policy_scopes["corse", "d9d_environment_access"]["n_communes"] == 0
    assert correlation_and_policy_scopes["corse", "d9e_barriers_access"]["social_housing"]["n"] == 0
