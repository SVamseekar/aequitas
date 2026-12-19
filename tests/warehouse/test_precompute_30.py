"""Tests for precompute_all_sections — verifies full 55-section x 30-combo coverage.

Tests marked requires_data read the real pipeline inputs; the rest use frames
built here.
"""
import numpy as np
import pandas as pd
import pytest

from aequitas.core.config import PipelineConfig
from aequitas.intelligence.engine import InsightEngine
from aequitas.intelligence.section_registry import SECTION_REGISTRY
from aequitas.warehouse.precompute import (
    _build_gap_to_target,
    _build_ranking_df,
    _dispatch,
    _load_sources,
    _Sources,
    precompute_all_sections,
)

# These integration tests read the real pipeline inputs.
requires_data = pytest.mark.requires_data


@pytest.fixture
def cfg() -> PipelineConfig:
    return PipelineConfig()


@requires_data
def test_precomputes_30_combos_times_55_sections(cfg):
    results = precompute_all_sections(cfg)
    assert len(results) == 30 * 55


@requires_data
def test_every_registered_section_appears_in_every_combo(cfg):
    results = precompute_all_sections(cfg)
    seen = {(r["region"], r["urban_rural"], r["section_id"]) for r in results}
    assert len(seen) == 30 * 55
    for section_id in SECTION_REGISTRY:
        matching = [r for r in results if r["section_id"] == section_id]
        assert len(matching) == 30, f"{section_id} missing combos"


@requires_data
def test_all_sections_produce_non_empty_stats_at_national_scope(cfg):
    results = precompute_all_sections(cfg)
    national_all = [
        r for r in results
        if r["region"] == "all" and r["urban_rural"] == "all"
    ]
    empty = [r["section_id"] for r in national_all if r["stats"] == {}]
    assert empty == [], f"unexpectedly empty at national scope: {empty}"


_POLICY_SCENARIO_NARRATIVE_SECTIONS = {
    "ps1_freq_restoration",
    "ps2_evening_extension",
    "ps3_drt_rural",
    "ps4_franchise",
    "ps5_scenario_comparison",
    "g5_scenario_model",
}


@requires_data
def test_policy_scenario_sections_render_non_empty_narratives(cfg):
    """A19 regression: ps1-ps5/g5 must always render a narrative.

    policy_scenarios.parquet is England-wide (not region/area-type scoped),
    so every one of the 30 region/urban_rural combos must produce a
    non-empty narrative for these sections — never silently suppressed.
    """
    results = precompute_all_sections(cfg)
    scenario_results = [r for r in results if r["section_id"] in _POLICY_SCENARIO_NARRATIVE_SECTIONS]
    assert len(scenario_results) == 30 * len(_POLICY_SCENARIO_NARRATIVE_SECTIONS)
    empty = [
        (r["section_id"], r["region"], r["urban_rural"])
        for r in scenario_results
        if not r["narrative"]
    ]
    assert empty == [], f"empty narrative for policy scenario sections: {empty}"


@requires_data
def test_f5_rural_penalty_renders_narrative_for_every_combo(cfg):
    """f5_rural_penalty must render a narrative for all 30 combos.

    Regions with zero LSOAs of one settlement type (e.g. London has 0
    Rural LSOAs) hit the insufficient_data sentinel from
    build_urban_rural_gap_stats, but urban_rural_gap.j2 still renders an
    explicit "insufficient data" narrative for that case (suppress >
    mislead, never silently empty).
    """
    results = precompute_all_sections(cfg)
    f5_results = [r for r in results if r["section_id"] == "f5_rural_penalty"]
    assert len(f5_results) == 30
    empty = [(r["region"], r["urban_rural"]) for r in f5_results if not r["narrative"]]
    assert empty == [], f"empty narrative for f5_rural_penalty: {empty}"


@requires_data
def test_gap_to_target_uses_fixed_national_median_across_regions(cfg):
    results = precompute_all_sections(cfg)
    a7_results = [
        r for r in results
        if r["section_id"] == "a7_investment_gap" and r["stats"] and not r["stats"].get("insufficient_data")
    ]
    targets = {
        r["region"]: r["stats"].get("target")
        for r in a7_results
        if r["urban_rural"] == "all"
    }
    # All regions must be judged against the SAME national yardstick (§2.5 fix)
    assert len(set(targets.values())) == 1
    assert all(r["stats"].get("target_description") == "national median" for r in a7_results)


def _gap_frame() -> pd.DataFrame:
    """40 LSOAs: 20 at 2 trips/capita, 20 at 8."""
    return pd.DataFrame({"trips_per_capita": [2.0] * 20 + [8.0] * 20})


def test_gap_to_target_states_no_annual_cost() -> None:
    stats = _build_gap_to_target(_gap_frame(), national_median=5.0)
    assert stats["total_annual_cost_m"] is None
    assert (stats["n_below"], stats["pct_below"], stats["mean_gap"]) == (20, 50.0, 3.0)


def test_gap_to_target_narrative_states_no_money() -> None:
    stats = _build_gap_to_target(_gap_frame(), national_median=5.0)
    narrative = InsightEngine().generate("a7_investment_gap", stats=stats)["narrative"]
    assert "20 areas" in narrative
    assert "3.0 trips/capita" in narrative
    assert "£" not in narrative
    assert "COST-004" not in narrative


def test_ranking_df_trip_shortfall_is_the_regional_sum() -> None:
    policy_df = pd.DataFrame({
        "lsoa_cd": ["a", "b", "c", "d", "e"],
        "region": ["London", "London", "London", "South East", "North West"],
        "trips_per_capita": [1.0, 3.0, 9.0, 8.0, np.nan],
        "population": [100, 200, 300, 400, 500],
    })
    df = _build_ranking_df(policy_df, pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
    # median of (1, 3, 9, 8) = 5.5: London = 4.5 x 100 + 2.5 x 200
    by_lsoa = df.set_index("lsoa_cd")["trip_shortfall"]
    assert by_lsoa[["a", "b", "c"]].tolist() == [950.0, 950.0, 950.0]
    assert by_lsoa["d"] == 0.0
    assert pd.isna(by_lsoa["e"])  # unobserved service level is not a zero shortfall


def test_ranking_df_trip_shortfall_is_null_without_population() -> None:
    policy_df = pd.DataFrame({"lsoa_cd": ["a"], "region": ["London"], "trips_per_capita": [1.0]})
    df = _build_ranking_df(policy_df, pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
    assert df["trip_shortfall"].isna().all()


_N_MODEL = 600


def _model_frames() -> tuple[pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(0)
    codes = [f"E01{i:06d}" for i in range(_N_MODEL)]
    master = pd.DataFrame({
        "lsoa_cd": codes,
        "imd_score": rng.uniform(1, 70, _N_MODEL),
        "nocar_pct": rng.uniform(1, 60, _N_MODEL),
        "elderly_pct": rng.uniform(5, 40, _N_MODEL),
    })
    filtered = pd.DataFrame({"lsoa_cd": codes, "trips_per_capita": master["nocar_pct"] / 10})
    return filtered, master


def _sources(**overrides: object) -> _Sources:
    base: dict[str, object] = {name: pd.DataFrame() for name in (
        "policy_df", "equity_df", "route_geometries_df", "route_urban_rural_df",
        "route_trip_frequency_df", "route_clusters_df", "lsoa_clusters_df", "shap_df",
        "anomalies_df", "lta_df", "policy_scenarios_df", "service_levels_df",
        "service_quality_df", "appraisal_df", "ranking_df", "correlation_df",
    )}
    base.update(equity_summary={}, national_median_trips_per_capita=0.0, rf_r2=0.4719)
    base.update(overrides)
    return _Sources(**base)


def test_ml_dispatch_fits_the_filtered_frame_with_master_features() -> None:
    filtered, master = _model_frames()
    stats = _dispatch(
        section_id="g3_coverage_model", region="all", urban_rural="all", region_name="England",
        filtered=filtered, region_df=filtered, lsoa_cds=filtered["lsoa_cd"],
        sources=_sources(master_lsoa_df=master),
    )
    assert stats["n_lsoas"] == _N_MODEL
    assert stats["top_feature"] == "nocar_pct"
    assert stats["r2"] != 0.4719
    assert len(stats["y_true"]) == len(stats["y_pred"]) == _N_MODEL


def test_load_sources_reads_the_master_lsoa_table(tmp_path) -> None:
    filtered, master = _model_frames()
    audit, processed = tmp_path / "audit", tmp_path / "processed"
    audit.mkdir()
    processed.mkdir()
    policy = filtered.assign(
        region="London", urban_rural="Urban", imd_score=master["imd_score"], population=1000,
    )
    policy.to_parquet(audit / "lsoa_policy_synthesis.parquet")
    policy[["lsoa_cd"]].to_parquet(audit / "lsoa_equity_metrics.parquet")
    other_columns = (
        "unemployment_rate", "income_score", "nonwhite_pct", "employment_score",
        "health_score", "crime_score", "living_env_score", "barriers_score",
    )
    master.assign(**dict.fromkeys(other_columns, 1.0)).to_parquet(audit / "master_lsoa_table.parquet")
    sources = _load_sources(PipelineConfig(audit_dir=audit, processed_dir=processed))
    assert len(sources.master_lsoa_df) == _N_MODEL
    assert "nocar_pct" in sources.master_lsoa_df
