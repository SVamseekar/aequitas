"""Tests for misc.py — covers a3, a5, b2, b3, c1, c2, d7, f3 (stub), f4 (stub), g2, bsa3."""
import pandas as pd
import pytest

from aequitas.warehouse.stats_builders.misc import build_misc_stats


def test_null_sunday_and_evening_are_unknown_not_zero():
    from aequitas.warehouse.stats_builders.misc import _build_operating_hours, _build_weekend_penalty

    na = pd.DataFrame({
        "total_weekday_departures": [10.0, 20.0],
        "total_sunday_departures": [float("nan")] * 2,
        "sunday_desert": pd.array([pd.NA, pd.NA], dtype="boolean"),
        "evening_isolated": pd.array([pd.NA, pd.NA], dtype="boolean"),
        "first_service_min": [300.0, 320.0],
        "last_service_min": [1200.0, 1210.0],
    })
    assert _build_weekend_penalty(na) == dict.fromkeys(["sunday_pct_drop", "n_sunday_desert", "pct_sunday_desert"])
    assert _build_operating_hours(na) == dict.fromkeys([
        "median_first_service", "median_last_service", "n_evening_isolated", "pct_evening_isolated",
    ])
    mixed = na.assign(
        total_sunday_departures=[5.0, float("nan")],
        sunday_desert=pd.array([False, pd.NA], dtype="boolean"),
        evening_isolated=pd.array([True, pd.NA], dtype="boolean"),
    )
    w = _build_weekend_penalty(mixed)
    assert w["n_sunday_desert"] == 0 and w["pct_sunday_desert"] == 0.0
    assert w["sunday_pct_drop"] == 50.0
    o = _build_operating_hours(mixed)
    assert o["n_evening_isolated"] == 1 and o["pct_evening_isolated"] == 100.0


def _policy_df():
    return pd.DataFrame({
        "lsoa_cd": [f"E0100000{i}" for i in range(1, 7)],
        "region": ["London", "London", "North East", "North East", "South East", "South East"],
        "imd_decile": [1, 1, 5, 5, 10, 10],
        "urban_rural": ["Urban", "Rural", "Urban", "Rural", "Urban", "Rural"],
        "sfca_score_norm": [0.0, 0.5, 0.0, 0.3, 0.8, 0.9],
        "population": [1000, 1000, 1000, 1000, 1000, 1000],
        "service_quality_index": [40.0, 30.0, 60.0, 55.0, 90.0, 85.0],
        "imd_score": [35.0, 33.0, 20.0, 18.0, 5.0, 4.0],
    })


def _service_levels_df():
    return pd.DataFrame({
        "lsoa_cd": [f"E0100000{i}" for i in range(1, 7)],
        "stop_count": [0, 2, 0, 3, 5, 4],
        "total_weekday_trips": [0, 100, 0, 150, 300, 250],
        "total_saturday_trips": [0, 70, 0, 100, 220, 180],
        "total_sunday_trips": [0, 0, 0, 30, 100, 90],
    })


def _policy_df_large():
    """30-row variant of _policy_df() (5x repeats), for builders gated by
    _MIN_LSOAS_FOR_COVERAGE_STATS (a3, a5)."""
    base = _policy_df()
    repeated = pd.concat([base] * 5, ignore_index=True)
    repeated["lsoa_cd"] = [f"E01{i:06d}" for i in range(len(repeated))]
    return repeated


def _service_levels_df_large():
    """30-row variant of _service_levels_df() matching _policy_df_large()."""
    base = _service_levels_df()
    repeated = pd.concat([base] * 5, ignore_index=True)
    repeated["lsoa_cd"] = [f"E01{i:06d}" for i in range(len(repeated))]
    return repeated


def _service_quality_df():
    return pd.DataFrame({
        "lsoa_cd": [f"E0100000{i}" for i in range(1, 7)],
        "first_service_min": [360, 390, 400, 420, 350, 380],
        "last_service_min": [1140, 1080, 1100, 1020, 1200, 1150],
        "evening_isolated": [True, False, True, False, False, False],
        "total_weekday_departures": [0, 100, 0, 150, 300, 250],
        "total_sunday_departures": [0, 0, 0, 30, 100, 90],
        "sunday_desert": [True, True, True, False, False, False],
    })


def _route_geometries_df():
    return pd.DataFrame({
        "primary_region": ["London"] * 5,
        "length_km": [10.0, 12.0, 14.0, 50.0, 11.0],
        "stop_count": [20, 22, 24, 60, 21],
    })


def _anomalies_df():
    return pd.DataFrame({
        "anomaly_type": [
            "normal", "normal", "positive_deprived_well_served",
            "inefficiency_affluent_poor_served", "policy_failure_elderly_no_service",
            "policy_failure_elderly_no_service",
        ],
        "both_anomaly": [False, False, True, True, True, True],
    })


def _lta_df():
    return pd.DataFrame({
        "lad_nm": ["A", "B", "C", "D"],
        "readiness_tier": ["Tier 1 — High", "Tier 2 — Medium", "Tier 2 — Medium", "Tier 3 — Low"],
    })


def _synthetic_a3_inputs():
    """30-LSOA synthetic fixture with unequal populations and explicit stops/centroids.

    20 covered LSOAs (within ~334 m of active England bus stop) carry 4,500 residents each (90,000).
    10 uncovered LSOAs (> 400 m from active stops; includes an inactive/non-bus/Wales stop nearby
    at ~200 m and an active stop at ~500 m) carry 100 residents each (1,000).
    Unweighted LSOA share would be 66.7%, whereas population-weighted share is 90,000 / 91,000 = 98.901%.
    """
    rows = []
    centroids = []
    for i in range(20):
        code = f"E01{i:06d}"
        rows.append({
            "lsoa_cd": code,
            "region": "London" if i < 10 else "South East",
            "imd_decile": 5,
            "urban_rural": "Urban",
            "population": 4500,
            "service_quality_index": 70.0,
            "imd_score": 15.0,
        })
        centroids.append({"lsoa_code": code, "lat": 51.5000, "lon": -0.1000})

    for i in range(20, 30):
        code = f"E01{i:06d}"
        rows.append({
            "lsoa_cd": code,
            "region": "North East" if i < 26 else "South West",
            "imd_decile": 2,
            "urban_rural": "Rural",
            "population": 100,
            "service_quality_index": 20.0,
            "imd_score": 30.0,
        })
        # Far from the 51.5 stop; ~500 m away from the 52.0045 stop
        centroids.append({"lsoa_code": code, "lat": 52.0000, "lon": -0.1000})

    stops = pd.DataFrame({
        "ATCOCode": ["01000001", "01000002", "01000003", "01000004", "51000005"],
        "StopType": ["BCT", "BCS", "BCT", "RLY", "BCT"],
        "Status": ["active", "active", "inactive", "active", "active"],
        # 51.5030 is ~334 m north of 51.5000 (within 400 m)
        # 52.0045 is ~500 m north of 52.0000 (beyond 400 m)
        # inactive, RLY, and Welsh (ATCO 5...) stops sit ~200 m from 52.0000 and must be ignored
        "Latitude": [51.5030, 52.0045, 52.0018, 52.0018, 52.0018],
        "Longitude": [-0.1000, -0.1000, -0.1000, -0.1000, -0.1000],
    })
    return pd.DataFrame(rows), pd.DataFrame(centroids), stops


def test_a3_walking_distance_population_weighted_buffer_all_region():
    policy_df, centroids_df, stops_df = _synthetic_a3_inputs()
    stats = build_misc_stats(
        "a3_walking_distance", region="all", region_name="all", urban_rural="all",
        policy_df=policy_df, service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=None,
        stops_df=stops_df, centroids_df=centroids_df,
    )
    assert stats["pct_covered"] == pytest.approx(90_000 / 91_000 * 100)
    assert stats["pop_zero_access"] == pytest.approx(1_000.0)
    assert stats["n_zero_access"] == 10
    assert "pct_zero_access" not in stats
    assert stats["population_weighted"] is True
    assert stats["worst_region"] == "North East"


def test_a3_omits_worst_region_for_single_region_scope():
    policy_df, centroids_df, stops_df = _synthetic_a3_inputs()
    stats = build_misc_stats(
        "a3_walking_distance", region="E12000007", region_name="London", urban_rural="all",
        policy_df=policy_df, service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=None,
        stops_df=stops_df, centroids_df=centroids_df,
    )
    assert "worst_region" not in stats
    assert stats["population_weighted"] is True


def test_a3_walking_distance_reads_stops_and_centroids_from_disk(tmp_path):
    policy_df, centroids_df, stops_df = _synthetic_a3_inputs()
    processed = tmp_path / "processed"
    raw = tmp_path / "raw"
    processed.mkdir()
    raw.mkdir()
    centroids_df.to_parquet(processed / "lsoa_centroids.parquet", index=False)
    stops_df.to_parquet(processed / "naptan_stops.parquet", index=False)

    stats = build_misc_stats(
        "a3_walking_distance", region="all", region_name="all", urban_rural="all",
        policy_df=policy_df, service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=None,
        processed_dir=processed, raw_dir=raw,
    )
    assert stats["pct_covered"] == pytest.approx(90_000 / 91_000 * 100)
    assert stats["pop_zero_access"] == pytest.approx(1_000.0)
    assert stats["n_zero_access"] == 10
    assert stats["population_weighted"] is True


def test_a3_walking_distance_missing_inputs_return_null_with_reason(tmp_path):
    policy_df, centroids_df, stops_df = _synthetic_a3_inputs()
    empty_processed = tmp_path / "missing_processed"
    empty_raw = tmp_path / "missing_raw"
    empty_processed.mkdir()
    empty_raw.mkdir()

    # Missing centroids and stops on disk
    missing_both = build_misc_stats(
        "a3_walking_distance", region="all", region_name="all", urban_rural="all",
        policy_df=policy_df, service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=None,
        processed_dir=empty_processed, raw_dir=empty_raw,
    )
    assert missing_both["pct_covered"] is None
    assert missing_both["pop_zero_access"] is None
    assert missing_both["n_zero_access"] is None
    assert missing_both["population_weighted"] is True
    assert missing_both["insufficient_data"] is True
    assert missing_both["reason"]

    # Centroids present on disk, stops missing
    centroids_df.to_parquet(empty_processed / "lsoa_centroids.parquet", index=False)
    missing_stops = build_misc_stats(
        "a3_walking_distance", region="all", region_name="all", urban_rural="all",
        policy_df=policy_df, service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=None,
        processed_dir=empty_processed, raw_dir=empty_raw,
    )
    assert missing_stops["pct_covered"] is None
    assert missing_stops["pop_zero_access"] is None
    assert missing_stops["n_zero_access"] is None
    assert "stops" in missing_stops["reason"].lower()

    # Empty explicit stops DataFrame
    empty_stops = build_misc_stats(
        "a3_walking_distance", region="all", region_name="all", urban_rural="all",
        policy_df=policy_df, service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=None,
        stops_df=stops_df.iloc[:0], centroids_df=centroids_df,
    )
    assert empty_stops["pct_covered"] is None
    assert empty_stops["reason"]


def test_a3_coverage_gap_template_drops_unsourced_claims_and_renders_reason():
    from aequitas.intelligence.engine import InsightEngine

    policy_df, centroids_df, stops_df = _synthetic_a3_inputs()
    stats = build_misc_stats(
        "a3_walking_distance", region="all", region_name="all", urban_rural="all",
        policy_df=policy_df, service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=None,
        stops_df=stops_df, centroids_df=centroids_df,
    )
    engine = InsightEngine()
    rendered = engine.generate("a3_walking_distance", region="all", urban_rural="all", stats=stats)
    assert not rendered["suppressed"]
    assert "98.9%" in rendered["narrative"]
    assert "1,000" in rendered["narrative"]
    assert "None" not in rendered["narrative"]
    for forbidden in ("15,000", "40,000", "1.5–3.0", "2SFCA"):
        assert forbidden not in rendered["narrative"]

    unavailable = engine.generate(
        "a3_walking_distance",
        region="all",
        urban_rural="all",
        stats={
            "pct_covered": None,
            "pop_zero_access": None,
            "n_zero_access": None,
            "population_weighted": True,
            "insufficient_data": True,
            "n_lsoas": 30,
            "reason": "active England NaPTAN bus stops are missing on disk",
        },
    )
    assert not unavailable["suppressed"]
    assert "missing on disk" in unavailable["narrative"]


def test_a3_walking_distance_insufficient_data_below_minimum_lsoa_count():
    """A17: a near-empty filtered slice (e.g. London/rural) returns a sentinel, not {}."""
    stats = build_misc_stats(
        "a3_walking_distance", region="E12000007", region_name="London", urban_rural="rural",
        policy_df=_policy_df(), service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=None,
    )
    assert stats == {"insufficient_data": True, "n_lsoas": 6}


def test_a3_walking_distance_epsg27700_399m_vs_401m_boundary():
    from pyproj import Transformer

    to_wgs84 = Transformer.from_crs("EPSG:27700", "EPSG:4326", always_xy=True)

    rows = []
    cent_bng = []
    for i in range(20):
        code = f"E01{i:06d}"
        rows.append({"lsoa_cd": code, "region": "North East", "population": 200})
        cent_bng.append((code, 400_000.0, 667_000.0))
    for i in range(20, 30):
        code = f"E01{i:06d}"
        rows.append({"lsoa_cd": code, "region": "North East", "population": 100})
        cent_bng.append((code, 420_000.0, 667_000.0))

    policy_df = pd.DataFrame(rows)
    cx = [c[1] for c in cent_bng]
    cy = [c[2] for c in cent_bng]
    clon, clat = to_wgs84.transform(cx, cy)
    centroids_wgs = pd.DataFrame({
        "lsoa_code": [c[0] for c in cent_bng],
        "lat": clat,
        "lon": clon,
    })

    # 399.0 m due north -> inside 400 m; 400.3 m and 401.0 m due north at ~55.9N -> outside 400 m
    # (near 55N a 400.3 m BNG offset has a sphere chord < 400 m and would fail without EPSG:27700).
    sx = [400_000.0, 420_000.0, 420_000.0]
    sy = [667_399.0, 667_400.3, 667_401.0]
    slon, slat = to_wgs84.transform(sx, sy)
    stops_wgs = pd.DataFrame({
        "ATCOCode": ["41000001", "41000002", "41000003"],
        "StopType": ["BCT", "BCT", "BCT"],
        "Status": ["active", "active", "active"],
        "Latitude": slat,
        "Longitude": slon,
    })

    stats = build_misc_stats(
        "a3_walking_distance", region="all", region_name="all", urban_rural="all",
        policy_df=policy_df, service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=None,
        stops_df=stops_wgs, centroids_df=centroids_wgs,
    )
    assert stats["pct_covered"] == pytest.approx(4_000 / 5_000 * 100)
    assert stats["pop_zero_access"] == pytest.approx(1_000.0)
    assert stats["n_zero_access"] == 10

    # Also verify direct BNG Easting/Northing inputs without WGS84 stop columns.
    centroids_bng = pd.DataFrame({
        "lsoa_code": [c[0] for c in cent_bng],
        "x": cx,
        "y": cy,
    })
    stops_bng = pd.DataFrame({
        "ATCOCode": ["41000001", "41000003"],
        "StopType": ["BCT", "BCT"],
        "Status": ["active", "active"],
        "Easting": [400_000.0, 420_000.0],
        "Northing": [667_399.0, 667_401.0],
    })
    stats_bng = build_misc_stats(
        "a3_walking_distance", region="all", region_name="all", urban_rural="all",
        policy_df=policy_df, service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=None,
        stops_df=stops_bng, centroids_df=centroids_bng,
    )
    assert stats_bng["pct_covered"] == pytest.approx(4_000 / 5_000 * 100)
    assert stats_bng["pop_zero_access"] == pytest.approx(1_000.0)
    assert stats_bng["n_zero_access"] == 10


def test_a3_walking_distance_unmatched_lsoa_returns_null_with_reason():
    policy_df, centroids_df, stops_df = _synthetic_a3_inputs()
    # 29 matched covered LSOAs (pop 100 each) + 1 unmatched LSOA (pop 1,000,000).
    covered_codes = policy_df["lsoa_cd"].iloc[:29].tolist()
    centroids_subset = centroids_df.iloc[:29].copy()
    centroids_subset["lat"] = 51.5000
    centroids_subset["lon"] = -0.1000
    policy_subset = pd.DataFrame({
        "lsoa_cd": covered_codes + ["E01999999"],
        "region": ["London"] * 30,
        "population": [100] * 29 + [1_000_000],
    })
    stats = build_misc_stats(
        "a3_walking_distance", region="all", region_name="all", urban_rural="all",
        policy_df=policy_subset, service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=None,
        stops_df=stops_df, centroids_df=centroids_subset,
    )
    assert stats["pct_covered"] is None
    assert stats["pop_zero_access"] is None
    assert stats["n_zero_access"] is None
    assert stats["population_weighted"] is True
    assert stats["insufficient_data"] is True
    assert "centroid" in stats["reason"].lower()


@pytest.mark.parametrize("missing_col", ["StopType", "Status", "ATCOCode"])
def test_a3_walking_distance_requires_stop_filter_columns(missing_col: str):
    policy_df, centroids_df, stops_df = _synthetic_a3_inputs()
    incomplete_stops = stops_df.drop(columns=[missing_col])
    stats = build_misc_stats(
        "a3_walking_distance", region="all", region_name="all", urban_rural="all",
        policy_df=policy_df, service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=None,
        stops_df=incomplete_stops, centroids_df=centroids_df,
    )
    assert stats["pct_covered"] is None
    assert stats["pop_zero_access"] is None
    assert stats["n_zero_access"] is None
    assert stats["population_weighted"] is True
    assert stats["insufficient_data"] is True
    assert missing_col.lower() in stats["reason"].lower()


def test_a3_walking_distance_rejects_lat_lon_only_stops_without_filters():
    policy_df, centroids_df, stops_df = _synthetic_a3_inputs()
    lat_lon_only = stops_df[["Latitude", "Longitude"]].copy()
    stats = build_misc_stats(
        "a3_walking_distance", region="all", region_name="all", urban_rural="all",
        policy_df=policy_df, service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=None,
        stops_df=lat_lon_only, centroids_df=centroids_df,
    )
    assert stats["pct_covered"] is None
    assert stats["pop_zero_access"] is None
    assert stats["n_zero_access"] is None
    assert stats["insufficient_data"] is True
    assert "stoptype" in stats["reason"].lower()


def test_a5_service_deserts_counts_zero_stop_lsoas():
    stats = build_misc_stats(
        "a5_service_deserts", region="all", region_name="all", urban_rural="all",
        policy_df=_policy_df_large(), service_levels_df=_service_levels_df_large(),
        service_quality_df=None, route_geometries_df=None, anomalies_df=None, lta_df=None,
    )
    assert stats["n_desert_lsoas"] == 10
    assert stats["pop_affected"] == pytest.approx(10_000.0)
    assert stats["mean_imd_score"] == pytest.approx((35.0 + 20.0) / 2)


def test_a5_service_deserts_insufficient_data_below_minimum_lsoa_count():
    """A17: a near-empty filtered slice (e.g. London/rural) returns a sentinel, not {}."""
    stats = build_misc_stats(
        "a5_service_deserts", region="E12000007", region_name="London", urban_rural="rural",
        policy_df=_policy_df(), service_levels_df=_service_levels_df(),
        service_quality_df=None, route_geometries_df=None, anomalies_df=None, lta_df=None,
    )
    assert stats == {"insufficient_data": True, "n_lsoas": 6}


def test_b2_operating_hours_formats_hhmm_strings():
    stats = build_misc_stats(
        "b2_operating_hours", region="all", region_name="all", urban_rural="all",
        policy_df=_policy_df(), service_levels_df=None, service_quality_df=_service_quality_df(),
        route_geometries_df=None, anomalies_df=None, lta_df=None,
    )
    assert ":" in stats["median_first_service"]
    assert ":" in stats["median_last_service"]
    assert stats["n_evening_isolated"] == 2
    assert stats["pct_evening_isolated"] == pytest.approx(2 / 6 * 100)


def test_b3_weekend_penalty_computes_pct_drops():
    # NOTE: lsoa_service_levels.total_weekday_trips/total_sunday_trips are
    # zero-filled in production (see MEMORY.md Critical Data Traps), so this
    # builder reads from lsoa_service_quality (total_weekday_departures /
    # total_sunday_departures / sunday_desert) instead — no Saturday figure
    # exists in any audit table, so saturday_pct_drop is omitted.
    stats = build_misc_stats(
        "b3_weekend_penalty", region="all", region_name="all", urban_rural="all",
        policy_df=_policy_df(), service_levels_df=None,
        service_quality_df=_service_quality_df(), route_geometries_df=None, anomalies_df=None, lta_df=None,
    )
    weekday = 800.0
    sunday = 220.0
    assert stats["sunday_pct_drop"] == pytest.approx((1 - sunday / weekday) * 100)
    assert "saturday_pct_drop" not in stats
    assert stats["n_sunday_desert"] == 3


def test_c1_route_length_uses_describe_distribution():
    stats = build_misc_stats(
        "c1_route_length", region="E12000007", region_name="London", urban_rural="all",
        policy_df=_policy_df(), service_levels_df=None, service_quality_df=None,
        route_geometries_df=_route_geometries_df(), anomalies_df=None, lta_df=None,
    )
    assert stats["metric_name"] == "route length"
    assert stats["unit"] == "km"
    assert stats["median"] == pytest.approx(12.0)
    assert stats["skew_label"] in ("right-skewed (positive)", "left-skewed (negative)", "approximately symmetric")


def test_c2_stops_per_route_uses_stop_count():
    stats = build_misc_stats(
        "c2_stops_per_route", region="E12000007", region_name="London", urban_rural="all",
        policy_df=_policy_df(), service_levels_df=None, service_quality_df=None,
        route_geometries_df=_route_geometries_df(), anomalies_df=None, lta_df=None,
    )
    assert stats["metric_name"] == "stops per route"
    assert stats["median"] == pytest.approx(22.0)


def test_d7_deprivation_urban_rural_finds_worst_and_best_cells():
    stats = build_misc_stats(
        "d7_deprivation_urban_rural", region="all", region_name="all", urban_rural="all",
        policy_df=_policy_df(), service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=None,
    )
    assert stats["worst_cell"]["value"] == pytest.approx(30.0)
    assert stats["best_cell"]["value"] == pytest.approx(90.0)
    assert "Decile" in stats["worst_cell"]["label"]


def test_g2_anomalies_counts_each_type():
    stats = build_misc_stats(
        "g2_anomalies", region="all", region_name="all", urban_rural="all",
        policy_df=_policy_df(), service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=_anomalies_df(), lta_df=None,
    )
    assert stats["n_anomalies"] == 4
    assert stats["n_positive"] == 1
    assert stats["n_inefficiency"] == 1
    assert stats["n_policy_failure"] == 2
    assert stats["pct_anomalies"] == pytest.approx(4 / 6 * 100)


def test_bsa3_tier_distribution_counts_each_tier():
    stats = build_misc_stats(
        "bsa3_tier_distribution", region="all", region_name="all", urban_rural="all",
        policy_df=_policy_df(), service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=_lta_df(),
    )
    assert stats["n_total"] == 4
    assert stats["n_tier1"] == 1
    assert stats["n_tier2"] == 2
    assert stats["n_tier3"] == 1
    assert stats["is_lad_level_unfiltered"] is False


@pytest.mark.parametrize("urban_rural", ["urban", "rural"])
def test_bsa3_tier_distribution_flags_lad_level_when_area_filtered(urban_rural: str):
    stats = build_misc_stats(
        "bsa3_tier_distribution", region="all", region_name="all", urban_rural=urban_rural,
        policy_df=_policy_df(), service_levels_df=None, service_quality_df=None,
        route_geometries_df=None, anomalies_df=None, lta_df=_lta_df(),
    )
    # LAD-grain data can't be subdivided — counts identical to "all".
    assert stats["n_total"] == 4
    assert stats["n_tier1"] == 1
    assert stats["n_tier2"] == 2
    assert stats["n_tier3"] == 1
    assert stats["is_lad_level_unfiltered"] is True


def test_empty_inputs_return_empty():
    empty = pd.DataFrame()
    # a3 returns the insufficient_data sentinel (A17), not {}, for an empty filtered slice.
    assert build_misc_stats("a3_walking_distance", region="all", region_name="all", urban_rural="all", policy_df=empty, service_levels_df=None, service_quality_df=None, route_geometries_df=None, anomalies_df=None, lta_df=None) == {"insufficient_data": True, "n_lsoas": 0}
    assert build_misc_stats("g2_anomalies", region="all", region_name="all", urban_rural="all", policy_df=_policy_df(), service_levels_df=None, service_quality_df=None, route_geometries_df=None, anomalies_df=empty, lta_df=None) == {}


def test_distribution_and_operating_hours_narratives_match_rounded_values() -> None:
    from aequitas.intelligence.engine import InsightEngine
    from aequitas.warehouse.precompute import _section_narrative

    engine = InsightEngine()
    dist = _section_narrative(
        engine,
        "c1_route_length",
        "all",
        "all",
        {
            "median": 10.0,
            "p10": 5.0,
            "p90": 20.0,
            "cv": 0.50006,
            "n_outliers": 0,
            "metric_name": "route length",
            "unit": "km",
            "skew_label": "approximately symmetric",
        },
    )
    assert "**50.0%**" in dist
    assert "**moderate variation**" in dist
    assert "high heterogeneity" not in dist

    hours = _section_narrative(
        engine,
        "b2_operating_hours",
        "all",
        "all",
        {
            "median_first_service": "06:00",
            "median_last_service": "22:00",
            "n_evening_isolated": 10,
            "pct_evening_isolated": 20.01,
        },
    )
    assert "20.0%" in hours
    assert "significant policy failure" in hours
    assert "critical policy failure" not in hours


def test_distribution_skew_uses_displayed_mean_median_and_deviation() -> None:
    from aequitas.warehouse.stats_builders.misc import _build_distribution_section

    routes = pd.DataFrame({"length_km": [0.95, 0.999, 0.999, 1.099]})
    stats = _build_distribution_section(routes, "all", "England", "length_km", "route length", "km")
    assert round(stats["mean"], 2) == 1.01
    assert round(stats["median"], 2) == 1.00
    assert round(stats["std"], 2) == 0.06
    assert stats["skew_label"] == "approximately symmetric"
