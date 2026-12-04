"""FR-6 contract tests, with an explicit opt-in gate for the rebuilt warehouse."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from aequitas.analytics.appraisal import AnnualInputs, Scheme, appraise, parameters
from aequitas.api.services.warehouse import DIMENSION_PREFIXES, query_provenance, query_sections
from aequitas.france.bands import france_service_bands
from aequitas.france.constants import REGION_NAME_BY_SLUG
from aequitas.france.pipeline import _join_access, _load_access
from aequitas.france.sections import precompute_france
from aequitas.intelligence.section_registry import SECTION_REGISTRY

DUTCH_LABEL = re.compile(
    r"WW share|Huur share|Buiten Europa|Restore OV frequency|Personenauto|NL sections:"
    r"|stedelijkheid|buitenlandse herkomst|CBS SES.WOA",
    re.IGNORECASE,
)
MODES = ("bus", "all")
AREA_TYPES = ("all", "urban", "rural")
APPRAISAL_FIELDS = (
    "time_benefit", "vot", "operating_cost", "fare_revenue", "carbon_benefit",
    "external_benefit", "external_table_benefit", "pv_benefits", "pv_costs", "npv",
    "pv_net_public_expenditure", "wider_impact_pv", "bcr",
)


def _assert_money_reasons(stats: dict[str, dict]) -> None:
    def check(block: dict, fields: tuple[str, ...], sid: str) -> None:
        for field in fields:
            assert field in block, (sid, field)
            if block[field] is None:
                assert block.get("unavailable", {}).get(field), (sid, field)

    def appraisal(block: dict, fields: tuple[str, ...], sid: str) -> None:
        check(block, (*APPRAISAL_FIELDS, *fields), sid)
        for case in ("low", "central", "high"):
            check(block["sensitivity"][case], APPRAISAL_FIELDS, f"{sid}/{case}")

    check(stats["a7_investment_gap"], ("total_annual_cost_m",), "a7_investment_gap")
    appraisal(stats["j1_economic_value"], ("annual_benefit",), "j1_economic_value")
    appraisal(stats["j2_bcr"], ("investment_m",), "j2_bcr")
    check(
        stats["j3_carbon"],
        ("co2_value_k", "carbon_price", "co2_saving_tonnes", "modal_shift_trips"),
        "j3_carbon",
    )
    for sid in (
        "g5_scenario_model",
        "ps1_freq_restoration",
        "ps2_evening_extension",
        "ps3_drt_rural",
        "ps4_franchise",
    ):
        block = stats[sid]["scenario"]
        check(block, (
            "estimated_annual_cost_m", "annual_time_benefit", "time_benefit_eur",
            "co2_value_eur", "bcr",
        ), sid)
        appraisal(block["appraisal"], (), sid)


def test_reach_uses_available_checkpoint_and_preserves_nulls(tmp_path: Path) -> None:
    regional = tmp_path / "reach" / "bretagne"
    regional.mkdir(parents=True)
    checkpoint = pd.DataFrame(
        {
            "iris_code": ["010010000", "010020000"],
            "dest_type": ["jobs", "jobs"],
            "t_15": [0, 99],
            "t_30": [0, None],
            "t_45": [2, None],
            "reason": [None, "routing unavailable"],
            "sfca_score_norm": [0.12, None],
            "region": "bretagne",
            "reference_date": "2026-08-19",
        }
    )
    checkpoint.attrs["input_fingerprint"] = "test-inputs"
    checkpoint.to_parquet(regional / "reach_france.parquet")
    sfca, reach, provenance = _load_access(tmp_path)
    assert reach["t_15"].iloc[0] == 0
    assert pd.isna(reach["t_15"].iloc[1])
    assert provenance["reach"][0]["file"] == "reach/bretagne/reach_france.parquet"
    areas = pd.DataFrame(
        {"iris_code": ["010010000", "010020000", "010030000"], "sfca_score_norm": [1, 1, 1]}
    )
    scores = _join_access(areas, sfca)["sfca_score_norm"]
    assert scores.iloc[0] == 0.12 and scores.iloc[1:].isna().all()

    national = checkpoint.assign(t_45=[9, None])
    national.to_parquet(tmp_path / "reach_france.parquet")
    _, refreshed, _ = _load_access(tmp_path)
    assert refreshed["t_45"].iloc[0] == 9
    assert pd.isna(refreshed["t_45"].iloc[1])


def test_bands_preserve_2023_population_and_unknown_service() -> None:
    iris = pd.DataFrame(
        {
            "iris_code": ["010010000", "010020000"],
            "region": ["bretagne", "bretagne"],
            "urban_rural": ["urban", "rural"],
            "population": [2034.5, None],
            "fedi_decile": [3, None],
            "stop_count": [0, None],
        }
    )
    bands = france_service_bands(iris)
    assert bands["population"].iloc[0] == 2034.5
    assert pd.isna(bands["population"].iloc[1])
    assert pd.isna(bands["imd_decile"].iloc[1]) and pd.isna(bands["stop_count"].iloc[1])
    assert bands["band"].tolist() == [1, 0]
    assert france_service_bands(iris.iloc[:0]).columns.equals(bands.columns)


def test_france_uses_shared_palma_and_concentration_rank_order() -> None:
    deciles = pd.Series(list(range(1, 11)) * 4)
    iris = pd.DataFrame(
        {
            "iris_code": [f"{i:09d}" for i in range(40)],
            "com": "29001",
            "region": "bretagne",
            "urban_rural": "urban",
            "population": 100.0,
            "fedi_decile": deciles,
            "within_400m": True,
            "fedi_score": 11.0 - deciles,
            "trips_per_capita": (deciles > 4).astype(float),
            "imd_decile": 11 - deciles,
        }
    )
    rows = precompute_france(iris)
    national = {
        row["section_id"]: row["stats"]
        for row in rows
        if row["region"] == row["urban_rural"] == "all"
    }
    assert set(national) == set(SECTION_REGISTRY)
    assert national["f1_gini"]["palma"] is None
    assert national["a4_coverage_equity"]["palma"] is None
    assert national["f1_gini"]["concentration_index"] == pytest.approx(0.4)
    assert (
        national["ps1_freq_restoration"]["scenario"]
        == national["ps5_scenario_comparison"]["rows"][0]
    )
    _assert_money_reasons(national)


@pytest.mark.parametrize("mode", MODES)
def test_sections_keep_appraisal_values_only_in_the_matching_scope(mode: str) -> None:
    iris = pd.DataFrame(
        [
            {
                "iris_code": f"{index:07d}{area_type:02d}",
                "region": region,
                "urban_rural": ur,
                "population": 100,
                "fedi_decile": 1,
            }
            for index, region in enumerate(REGION_NAME_BY_SLUG, start=1)
            for area_type, ur in enumerate(("urban", "rural"))
        ]
    )
    scheme = Scheme(
        country="france",
        scenario="ps1",
        region="bretagne",
        urban_rural="rural",
        mode="bus",
        opening_year=2027,
        price_year=parameters("france")["price_year"].value,
        years=1,
        purpose="commute",
        public_contract=True,
        capital_cost=100,
        residual_value=0,
        externalities_assessed_locally=True,
        source_title="Synthetic appraisal",
        url="https://example.test/appraisal",
        table_page="Test case",
        annual=AnnualInputs(
            baseline_passengers=1000,
            intervention_passengers=1200,
            time_saved_hours=0.1,
            local_operating_cost=200,
            local_fare_per_trip=0,
            net_tonnes_saved=0,
            net_other_external_benefits=0,
            public_tax_loss=0,
        ),
    )
    rows = precompute_france(
        iris, {"mode": mode, "bus_appraisals": {("bretagne", "rural", "bus", "ps1"): scheme}}
    )
    grouped: dict[tuple[str, str], dict[str, dict]] = {}
    for row in rows:
        stats, exhibit = row["stats"], row["chart_data"]
        assert "omit" not in stats and "omit" not in exhibit
        assert not DUTCH_LABEL.search(f"{stats} {exhibit} {row['narrative']}")
        grouped.setdefault((row["region"], row["urban_rural"]), {})[row["section_id"]] = stats

    assert set(grouped) == {
        (region, ur) for region in ("all", *REGION_NAME_BY_SLUG) for ur in AREA_TYPES
    }
    assert len(rows) == len(grouped) * len(SECTION_REGISTRY)
    expected = appraise("france", "ps1", scheme)
    assert expected["time_benefit"] > 0 and expected["bcr"] > 0
    for scope, stats in grouped.items():
        assert stats.keys() == SECTION_REGISTRY.keys()
        _assert_money_reasons(stats)
        scenario = stats["ps1_freq_restoration"]["scenario"]
        assert scenario == stats["ps5_scenario_comparison"]["rows"][0]
        j1 = stats["j1_economic_value"]
        j2 = stats["j2_bcr"]
        if (*scope, mode) == ("bretagne", "rural", "bus"):
            assert j1["annual_benefit"] == expected["time_benefit"]
            assert j2["bcr"] == expected["bcr"]
            assert scenario["estimated_annual_cost_m"] == 200 / 1_000_000
            assert scenario["bcr"] == j2["bcr"]
        else:
            assert j1["unavailable"]["annual_benefit"]
            assert j2["unavailable"]["bcr"]
            assert (
                scenario["unavailable"]["estimated_annual_cost_m"]
                == scenario["appraisal"]["unavailable"]["operating_cost"]
            )


@pytest.mark.requires_data
def test_rebuilt_france_warehouse_parity() -> None:
    path = Path(os.environ.get("AEQUITAS_FRANCE_PARITY_WAREHOUSE", "data/aequitas_france.duckdb"))
    assert path.is_file(), f"Build the France warehouse first: {path}"
    with duckdb.connect(str(path), read_only=True) as connection:
        records = connection.execute("""
            SELECT mode, region, urban_rural, section_id, stats, chart_data, narrative
            FROM section_results ORDER BY 1, 2, 3, 4
        """).fetchall()
        scopes = {(mode, region, area_type) for mode, region, area_type, *_ in records}
        assert scopes == {
            (mode, region, area_type)
            for mode in MODES
            for region in ("all", *REGION_NAME_BY_SLUG)
            for area_type in AREA_TYPES
        }
        grouped: dict[tuple, dict] = {}
        for mode, region, area_type, sid, stats, chart, narrative in records:
            payload = json.loads(stats)
            exhibit = json.loads(chart)
            assert payload.get("omit") is not True and exhibit.get("omit") is not True
            assert not DUTCH_LABEL.search(f"{stats} {chart} {narrative}"), (
                mode,
                region,
                area_type,
                sid,
            )
            grouped.setdefault((mode, region, area_type), {})[sid] = (payload, exhibit)
        assert len(records) == len(grouped) * len(SECTION_REGISTRY)
        for sections in grouped.values():
            assert sections.keys() == SECTION_REGISTRY.keys()
            stats = {sid: item[0] for sid, item in sections.items()}
            assert (
                stats["ps1_freq_restoration"]["scenario"]
                == stats["ps5_scenario_comparison"]["rows"][0]
            )
            _assert_money_reasons(stats)
        for mode in MODES:
            stats = {sid: item[0] for sid, item in grouped[mode, "all", "all"].items()}
            public_sections = {
                row["section_id"]: row
                for dimension in DIMENSION_PREFIXES
                for row in query_sections(connection, dimension, country="france", mode=mode)
            }
            assert public_sections.keys() == SECTION_REGISTRY.keys()
            for sid in (
                "b5_frequency_deprivation",
                "d1_coverage_deprivation",
                "d2_coverage_unemployment",
                "d3_coverage_car",
                "d4_coverage_elderly",
                "d5_coverage_income",
                "d9a_health_access",
                "d9b_employment_access",
                "d9c_crime_access",
                "d9e_barriers_access",
                "f3_ethnic_access",
                "c5_length_vs_frequency",
            ):
                assert stats[sid]["r"] is not None and stats[sid]["p_value"] is not None, (
                    mode,
                    sid,
                )
            pm25 = stats["d9d_environment_access"]
            assert pm25["r"] is not None and pm25["n_communes"] >= 3
            if pm25["resolution"] == "commune":
                assert pm25["source"]["commune_crosswalk"]["sha256"]
                assert pm25["p_value"] is None
            assert stats["a8_coverage_prediction"]["rf_r2_test"] is not None
            assert stats["b4_route_frequency"]["top_routes"]
            assert stats["c7_network_topology"]["n_cross_aom"] > 0
            assert stats["bsa3_tier_distribution"]["n_total"] > 0
        rural_missing, rural_zero = connection.execute("""
            SELECT count(*) FILTER (WHERE median_disposable_income IS NULL),
                   count(*) FILTER (WHERE median_disposable_income = 0)
            FROM iris_service_by_mode WHERE urban_rural = 'rural'
        """).fetchone()
        assert rural_missing > 0 and rural_zero == 0
        bad_band_join = connection.execute("""
            SELECT count(*) FROM iris_service_by_mode i
            FULL JOIN iris_access_bands b ON i.mode=b.mode AND i.iris_code=b.lsoa
            WHERE i.iris_code IS NULL OR b.lsoa IS NULL
               OR i.population IS DISTINCT FROM b.population
        """).fetchone()[0]
        assert bad_band_join == 0
        spread = connection.execute(
            "SELECT count(DISTINCT sfca_score_norm) FROM iris_2sfca"
        ).fetchone()[0]
        assert spread > 2
        bus = grouped["bus", "all", "all"]["f1_gini"][0]
        assert query_provenance(connection, "palma")["value"] == bus["palma"]
        assert query_provenance(connection, "ci")["value"] == bus["concentration_index"]


def test_parity_rejects_absent_money_fields_and_j3_null_reasons() -> None:
    areas = pd.DataFrame({
        "iris_code": ["290010101"], "region": ["bretagne"], "urban_rural": ["rural"],
    })
    stats = {
        row["section_id"]: row["stats"] for row in precompute_france(areas)
        if row["region"] == row["urban_rural"] == "all"
    }
    _assert_money_reasons(stats)
    annual_benefit = stats["j1_economic_value"].pop("annual_benefit")
    with pytest.raises(AssertionError, match="annual_benefit"):
        _assert_money_reasons(stats)
    stats["j1_economic_value"]["annual_benefit"] = annual_benefit
    stats["j3_carbon"]["unavailable"].pop("co2_value_k")
    with pytest.raises(AssertionError, match="co2_value_k"):
        _assert_money_reasons(stats)
