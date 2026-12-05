"""France scheme inputs reach the published section payloads."""

import json
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from aequitas.analytics.appraisal import AnnualInputs, Scheme
from aequitas.core.config import PipelineConfig
from aequitas.france import pipeline, sections
from aequitas.france.feed_selection import select_nap_feeds
from aequitas.france.schemes import (
    SCHEME_METADATA,
    load_france_scheme_data,
    scheme_service_sha256,
    section_rows,
)


@pytest.fixture
def areas() -> pd.DataFrame:
    return pd.DataFrame({
        "iris_code": ["350010001", "350010002", "350010003"],
        "com": ["35001"] * 3,
        "region": ["bretagne"] * 3,
        "urban_rural": ["urban"] * 3,
        "population": [100, 200, 300],
        "lat": [48.0, 48.1, 48.2],
        "lon": [-1.0, -1.1, -1.2],
        "trips_per_capita": [0.1, 0.2, 0.3],
        "fedi_decile": [1, 2, 3],
        "within_400m": [True, True, True],
        "headway_min": [30.0, 10.0, 10.0],
        "scheduled_km": [100.0, 25.0, 25.0],
        "baseline_boardings": [200.0, 100.0, 100.0],
        "aom_id": ["123"] * 3,
        "aom_name": ["Fixture AOM"] * 3,
        "aom_outturn": [[{"aom_id": "123", "source_file": "fixture.pdf"}]] * 3,
    })


def _stats(areas: pd.DataFrame, extras: dict) -> dict[str, dict]:
    rows = sections.precompute_france(areas, extras)
    return {row["section_id"]: row["stats"] for row in rows
            if row["region"] == "all" and row["urban_rural"] == "all"}


@pytest.fixture
def build_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, areas: pd.DataFrame,
) -> PipelineConfig:
    cfg = PipelineConfig(raw_dir=tmp_path / "raw", processed_dir=tmp_path / "processed")
    folder = cfg.processed_dir / "france"
    folder.mkdir(parents=True)
    (cfg.raw_dir / "france/nap_gtfs").mkdir(parents=True)
    density = areas[["com"]].drop_duplicates().assign(density_level=1)
    monkeypatch.setattr(pipeline, "FR_MODES", ("bus",))
    monkeypatch.setattr(pipeline, "_load_demographics", lambda *_: (areas, {"density": density}))
    monkeypatch.setattr(pipeline, "_load_aoms", lambda _raw, base, _cache: (base, None))
    monkeypatch.setattr(pipeline, "_load_access", lambda *_: (pd.DataFrame(), pd.DataFrame(), {}))
    monkeypatch.setattr(pipeline, "_attach_environment_sources", lambda *_: None)
    monkeypatch.setattr(pipeline, "_network_tables", lambda *_: (None, False))
    monkeypatch.setattr(pipeline, "_service_fingerprint", lambda *_: "fixture")
    # FR-6 requires IRIS scale. Section assertions use the original fixture cohort.
    service = pd.concat([areas.assign(fedi_score=0.5)] * 7_000, ignore_index=True)
    service["iris_code"] = [str(i).zfill(9) for i in service.index]
    service.to_parquet(folder / "iris_table_bus.parquet")
    monkeypatch.setattr(pipeline, "_read_service", lambda *_: (service, pd.DataFrame()))
    return cfg


def test_fr6_pack_passes_parquet_screens_into_section_stats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, areas: pd.DataFrame,
    build_pack: PipelineConfig,
) -> None:
    patterns = pd.DataFrame({
        "iris_code": areas["iris_code"], "feed": "fixture", "route_id": "r", "pattern": 1,
        "weekday_runs": 1, "boardable_stops": 1, "length_km": 4.0,
        "uses_route_parquet": True, "uses_stop_distances": False,
    })
    rural = Scheme(
        country="france", scenario="ps3", region="all", urban_rural="all",
        opening_year=2027, price_year=2022, source_title="Fixture appraisal",
        url="https://example.test/rural", table_page="1",
        annual=AnnualInputs(local_operating_cost=3_000),
    )
    records = section_rows(
        areas, 2027, {("all", "all", "bus", "ps3"): rural}, boarding_patterns=patterns,
    )
    # Inject positive screen outputs to exercise the Parquet adapters without a YAML fallback.
    for row in records:
        if row["region"] == row["urban_rural"] == "all" and row["section_id"] in {"j1", "j3"}:
            row["value"] = {"j1": 1200.0, "j3": 18.0}[row["section_id"]]
            row["reason"] = None
    processed = build_pack.processed_dir / "france"
    service = pd.read_parquet(processed / "iris_table_bus.parquet")
    selection = select_nap_feeds(build_pack.raw_dir / "france/nap_gtfs")
    metadata = {
        "bus_service_sha256": scheme_service_sha256(service),
        "service_snapshot": selection.service_snapshot(),
    }
    table = pa.Table.from_pandas(pd.DataFrame(records).assign(record_type="section"))
    pq.write_table(
        table.replace_schema_metadata({SCHEME_METADATA: json.dumps(metadata).encode()}),
        processed / "schemes.parquet",
    )
    expected = {row["section_id"]: json.loads(row["stats_json"]) for row in records
                if row["region"] == "all" and row["urban_rural"] == "all"}
    assert expected["ps1"]["opex_low_eur"] > 0
    seen = {}

    def build_warehouse(
        _by_mode: dict, dest: Path, *, extras_by_mode: dict, **_: object,
    ) -> Path:
        seen.update(_stats(areas, extras_by_mode["bus"]))
        all_stats = _stats(areas, {**extras_by_mode["bus"], "mode": "all"})
        all_a7 = all_stats["a7_investment_gap"]
        assert all_a7["people_gap"] is None
        assert all_a7["scheme_screen"]["reason"] == "No scheme screen for this filter."
        return dest

    monkeypatch.setattr(pipeline, "build_france_warehouse", build_warehouse)
    pipeline._build_pack(build_pack, tmp_path / "fixture.duckdb", cache_dir=tmp_path / "cache")
    gap = seen["a7_investment_gap"]
    assert gap["people_gap"] == 300
    assert gap["gap_trips"] == expected["a7"]["weekday_departure_gap"]
    assert gap["scheme_screen"]["aom_outturn"] == expected["a7"]["aom_outturn"]
    assert gap["total_annual_cost_m"] is None
    assert gap["opex_high_eur"] == expected["a7"]["opex_high_eur"] > 0
    assert gap["opex_low_eur"] == expected["a7"]["opex_low_eur"] > 0
    j1 = seen["j1_economic_value"]
    assert j1["annual_benefit"] == 1200.0
    assert j1["scheme_screen"]["time_method"] == expected["j1"]["time_method"]
    assert seen["j2_bcr"]["reason"] and seen["j2_bcr"]["bcr"] is None
    assert seen["j3_carbon"]["diversion_label"] == "observed in Île-de-France"
    assert seen["j3_carbon"]["co2_saving_tonnes"] == 18.0
    ps1 = seen["ps1_freq_restoration"]["scenario"]
    assert (ps1["opex_low_eur"], ps1["opex_high_eur"]) == (
        expected["ps1"]["opex_low_eur"], expected["ps1"]["opex_high_eur"],
    )
    assert ps1["estimated_annual_cost_m"] is None
    assert ps1["price_year"] == 2022
    assert seen["g5_scenario_model"]["scenario"] == ps1
    assert seen["ps2_evening_extension"]["scenario"]["unavailable"]["estimated_annual_cost_m"]
    benchmark = seen["ps3_drt_rural"]["scenario"]["benchmark"]
    assert benchmark["published_range"] == "€20–44 per TAD trip"
    procurement = seen["ps4_franchise"]["scheme_screen"]
    assert procurement["evidence_label"] == "upper quote observed in Île-de-France"
    assert procurement["published_procurement_high_eur"] == 250_000
    assert seen["bsa1_franchising_readiness"]["scheme_screen"] == procurement
    assert seen["bsa3_tier_distribution"]["scheme_screen"] == procurement
    comparison = seen["ps5_scenario_comparison"]
    assert comparison["scheme_screen"]["ranking"] == expected["ps5"]["ranking"]
    for field in ("lowest_annual_cost_low_eur", "lowest_annual_cost_high_eur"):
        assert comparison[field] == expected["ps5"][field] > 0
    assert comparison["rows"][0] == ps1

    fresh = service.assign(trips_per_capita=service.trips_per_capita * 2)
    monkeypatch.setattr(pipeline, "_read_service", lambda *_: (fresh, pd.DataFrame()))
    with pytest.raises(ValueError, match="Stale France scheme service snapshot"):
        pipeline._build_pack(build_pack, tmp_path / "fixture.duckdb", cache_dir=tmp_path / "cache")


def test_missing_scheme_screens_have_explicit_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, areas: pd.DataFrame,
    build_pack: PipelineConfig,
) -> None:
    rows = {}

    def build_warehouse(
        _by_mode: dict, dest: Path, *, extras_by_mode: dict, **_: object,
    ) -> Path:
        assert not extras_by_mode["bus"]["scheme_screens_built"]
        rows.update(_stats(areas, extras_by_mode["bus"]))
        return dest

    monkeypatch.setattr(pipeline, "build_france_warehouse", build_warehouse)
    pipeline._build_pack(build_pack, tmp_path / "fixture.duckdb", cache_dir=tmp_path / "cache")
    reason = "scheme screen not built"
    for section, field in [
        ("a7_investment_gap", "people_gap"),
        ("j1_economic_value", "annual_benefit"),
        ("j2_bcr", "bcr"),
        ("j3_carbon", "co2_saving_tonnes"),
        ("ps5_scenario_comparison", "lowest_annual_cost_low_eur"),
    ]:
        assert rows[section][field] is None
        assert rows[section]["unavailable"][field] == reason
        assert rows[section]["scheme_screen"]["reason"] == reason
    scenario = rows["ps1_freq_restoration"]["scenario"]
    assert scenario["unavailable"]["estimated_annual_cost_m"] == reason


def test_a7_region_bars_only_cover_known_regions(tmp_path: Path, areas: pd.DataFrame) -> None:
    areas["region"] = ["bretagne", "unknown", "nan"]
    folder = tmp_path / "france"
    folder.mkdir()
    pd.DataFrame(section_rows(areas, 2027)).assign(record_type="section").to_parquet(
        folder / "schemes.parquet"
    )
    gap = _stats(areas, load_france_scheme_data(tmp_path))["a7_investment_gap"]
    assert gap["people_gap"] == 300
    assert gap["chart_rows"] == [{"label": "Bretagne", "value": pytest.approx(15.0)}]


def test_null_scenario_money_has_no_price_year(tmp_path: Path, areas: pd.DataFrame) -> None:
    folder = tmp_path / "france"
    folder.mkdir()
    pd.DataFrame(section_rows(areas, 2027)).assign(record_type="section").to_parquet(
        folder / "schemes.parquet"
    )
    stats = _stats(areas, load_france_scheme_data(tmp_path))
    for section in ("ps2_evening_extension", "ps3_drt_rural", "ps4_franchise"):
        scenario = stats[section]["scenario"]
        assert scenario["estimated_annual_cost_m"] is None
        assert scenario["price_year"] is None
        assert scenario["unavailable"]["price_year"]
    for row in stats["ps5_scenario_comparison"]["scenarios"]:
        assert row["cost_m"] is None
        assert row["price_year"] is None
        assert row["unavailable"]["price_year"]
    ps4 = stats["ps4_franchise"]["scenario"]
    ps3 = stats["ps3_drt_rural"]["scenario"]
    assert "unspecified" in ps4["unavailable"]["price_year"]
    assert "price year" in ps3["unavailable"]["price_year"]


def test_missing_scenario_effects_have_field_specific_reasons(
    tmp_path: Path, areas: pd.DataFrame,
) -> None:
    areas["baseline_boardings"] = float("nan")
    folder = tmp_path / "france"
    folder.mkdir()
    records = section_rows(areas, 2027)
    for row in records:
        if row["section_id"] == "ps1" and row["region"] == row["urban_rural"] == "all":
            old_stats = json.loads(row["stats_json"])
            old_stats["unavailable"]["additional_trips"] = row["reason"]
            row["stats_json"] = json.dumps(old_stats)
    pd.DataFrame(records).assign(record_type="section").to_parquet(folder / "schemes.parquet")
    stats = _stats(areas, load_france_scheme_data(tmp_path))
    ps1 = stats["ps1_freq_restoration"]
    assert ps1["scenario"]["annual_additional_trips"] is None
    assert "demand" in ps1["scenario"]["unavailable"]["annual_additional_trips"]
    assert "demand" in ps1["scheme_screen"]["unavailable"]["additional_trips"]
    ps4 = stats["ps4_franchise"]["scenario"]
    for field, cause in {
        "annual_additional_trips": "demand",
        "time_benefit_eur": "travel-time",
        "annual_time_benefit": "travel-time",
        "co2_saving_t_yr": "emissions",
        "co2_value_eur": "carbon valuation",
    }.items():
        assert ps4[field] is None
        assert cause in ps4["unavailable"][field]


def test_reviewed_yaml_overrides_embedded_appraisal(tmp_path: Path, areas: pd.DataFrame) -> None:
    folder = tmp_path / "france"
    folder.mkdir()
    embedded = Scheme.model_validate({
        "country": "france", "scenario": "ps1", "region": "all", "urban_rural": "all",
        "opening_year": 2027, "price_year": 2022, "source_title": "Embedded review",
        "url": "https://example.test/embedded", "table_page": "1",
        "annual": {"local_operating_cost": 1000},
    })
    records = section_rows(areas, 2027, {("all", "all", "bus", "ps1"): embedded})
    parquet = pd.DataFrame(records).assign(record_type="section")
    inputs = pd.DataFrame([{
        "region": "all", "urban_rural": "all", "mode": "bus", "section_id": "ps1",
        "stats_json": embedded.model_dump_json(), "record_type": "appraisal_input",
    }])
    pd.concat([parquet, inputs], ignore_index=True).to_parquet(folder / "schemes.parquet")
    stats = _stats(areas, load_france_scheme_data(tmp_path))
    assert stats["ps1_freq_restoration"]["scenario"]["estimated_annual_cost_m"] == 0.001
    (folder / "bus_appraisals.yaml").write_text(
        """- country: france
  scenario: ps1
  region: all
  urban_rural: all
  opening_year: 2027
  price_year: 2022
  source_title: Authoritative review
  url: https://example.test/yaml
  table_page: '2'
  annual: {local_operating_cost: 2000}
""",
        encoding="utf-8",
    )
    stats = _stats(areas, load_france_scheme_data(tmp_path))
    scenario = stats["ps1_freq_restoration"]["scenario"]
    assert scenario["estimated_annual_cost_m"] == 0.002
    assert scenario["appraisal"]["scheme_evidence"]["url"] == "https://example.test/yaml"
    assert (stats["ps1_freq_restoration"]["scheme_screen"]["reason"]
            == "scheme screen uses a superseded reviewed appraisal")
    assert stats["ps5_scenario_comparison"]["scenarios"][0]["cost_m"] == 0.002
    (folder / "schemes.parquet").unlink()
    stats = _stats(areas, load_france_scheme_data(tmp_path))
    assert stats["ps1_freq_restoration"]["scenario"]["estimated_annual_cost_m"] == 0.002


def test_reviewed_yaml_supersedes_screens_without_an_embedded_appraisal(
    tmp_path: Path, areas: pd.DataFrame,
) -> None:
    folder = tmp_path / "france"
    folder.mkdir()
    pd.DataFrame(section_rows(areas, 2027)).assign(record_type="section").to_parquet(
        folder / "schemes.parquet"
    )
    yaml_path = folder / "bus_appraisals.yaml"
    evening = """- country: france
  scenario: ps2
  region: all
  urban_rural: all
  opening_year: 2027
  price_year: 2022
  source_title: Reviewed evening service
  url: https://example.test/evening
  table_page: '1'
  annual: {local_operating_cost: 100}
"""
    yaml_path.write_text(evening, encoding="utf-8")
    stats = _stats(areas, load_france_scheme_data(tmp_path))
    comparison = stats["ps5_scenario_comparison"]
    assert comparison["lowest_annual_cost_low_eur"] == 100
    assert comparison["lowest_annual_cost_high_eur"] == 100
    ps1, ps2, *_ = comparison["scheme_screen"]["rows"]
    assert ps1["low"] > 0
    assert ps2["low"] == ps2["high"] == 100
    assert ps2["reason"] is None
    assert comparison["scenarios"][1]["cost_m"] == 0.0001
    assert comparison["scenarios"][1]["price_year"] == 2022

    frequency = """- country: france
  scenario: ps1
  region: all
  urban_rural: all
  opening_year: 2027
  price_year: 2022
  source_title: Reviewed frequency restoration
  url: https://example.test/frequency
  table_page: '1'
  annual: {time_saved_hours: 0.1, net_tonnes_saved: 2}
"""
    yaml_path.write_text(evening + frequency, encoding="utf-8")
    stats = _stats(areas, load_france_scheme_data(tmp_path))
    scenario = stats["ps1_freq_restoration"]["scenario"]
    assert scenario["opex_low_eur"] is None
    assert scenario["opex_high_eur"] is None
    assert "incremental service quantity" in scenario["unavailable"]["opex_low_eur"]
    assert scenario["co2_saving_t_yr"] == 2
    assert scenario["co2_value_eur"] is not None
    assert scenario["price_year"] == 2022
    comparison = stats["ps5_scenario_comparison"]
    assert comparison["lowest_annual_cost_low_eur"] is None
    ps1, ps2, *_ = comparison["scheme_screen"]["rows"]
    assert ps1["low"] is ps1["high"] is None
    assert "incremental service quantity" in ps1["reason"]
    assert ps1["price_year"] is None
    assert ps2["low"] == ps2["high"] == 100

    yaml_path.write_text(
        evening + frequency.replace(", net_tonnes_saved: 2", ""), encoding="utf-8",
    )
    scenario = _stats(areas, load_france_scheme_data(tmp_path))["ps1_freq_restoration"]["scenario"]
    assert scenario["price_year"] is None
    assert scenario["unavailable"]["price_year"]
