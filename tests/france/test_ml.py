"""FR-4 section contracts, nulls and deterministic fits."""

import json

import numpy as np
import pandas as pd
import pytest
from sklearn.model_selection import train_test_split

from aequitas.france import ml
from aequitas.france.ml import (
    build_filtered_coverage_sections,
    build_section_results,
    prepare_iris_features,
)

SHAP_SECTIONS = ("a8_coverage_prediction", "d8_feature_importance", "g4_shap")
ROUTE_SECTIONS = ("c6_route_archetypes", "g1_route_clusters")


def test_scoped_coverage_without_splits_has_no_top_feature() -> None:
    iris = pd.DataFrame({
        "iris_code": [f"{i:09d}" for i in range(500)],
        "trips_per_capita": np.linspace(0, 5, 500),
        "fedi_score": 1.0,
        "elderly_share": 0.2,
        "unemp_rate": 0.1,
    })
    results = build_filtered_coverage_sections(iris)
    for section in (*SHAP_SECTIONS, "g3_coverage_model"):
        stats = results[section]["stats"]
        assert stats["rf_r2_test"] is not None
        assert stats["top_feature"] is stats["top_importance"] is None
        assert "SHAP" in stats["reason"]
        if section in SHAP_SECTIONS:
            assert "SHAP" in results[section]["chart_data"]["empty_reason"]


@pytest.fixture(scope="module")
def france_inputs() -> tuple[pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(658)
    n = 640
    rural = np.arange(n) < n // 2
    trips = rng.uniform(0.1, 1.5, n) + np.where(rural, 0, 5.0)
    iris = pd.DataFrame({
        "iris_code": [f"75000{i:04d}" for i in range(n)],
        "fedi_score": rng.normal(0, 0.4, n) + np.where(rural, 5, 0),
        "elderly_share": rng.uniform(0.01, 0.05, n) + np.where(rural, 0.25, 0.08),
        "unemp_rate": rng.uniform(0.03, 0.17, n),
        "no_car_share": rng.uniform(0.07, 0.20, n) + np.where(rural, 0, 0.55),
        "urban_rural": np.where(rural, "rural", "urban"),
        "trips_per_capita": trips,
        "sqi": trips * 10 + rng.uniform(0, 5, n),
        "stops_per_1k": np.where(rural, 0.1, 5) + rng.uniform(0, 3, n),
        "population": rng.integers(200, 3500, n),
    })
    iris.loc[0, "trips_per_capita"] = np.nan
    routes = pd.DataFrame({
        "route_id": [f"nap:{i}" for i in range(321)],
        "length_km": rng.uniform(3, 9, 321) + np.where(np.arange(321) < 160, 0, 40),
        "stop_count": rng.integers(5, 12, 321) + np.where(np.arange(321) < 160, 0, 30),
        "cross_aom": np.arange(321) >= 160,
    })
    routes["cross_aom"] = routes["cross_aom"].astype("boolean")
    routes.loc[320, "cross_aom"] = pd.NA
    return iris, routes


@pytest.fixture(scope="module")
def france_results(
    france_inputs: tuple[pd.DataFrame, pd.DataFrame],
) -> dict:
    return build_section_results(*france_inputs)


def test_all_eight_sections_and_held_out_fit(
    france_inputs: tuple[pd.DataFrame, pd.DataFrame], france_results: dict,
) -> None:
    assert len(france_results) == 8
    json.dumps(france_results, allow_nan=False)
    model = france_results["g3_coverage_model"]
    stats, chart = model["stats"], model["chart_data"]
    assert stats["n_iris"] == 639
    assert stats["n_train"] + stats["n_test"] == stats["n_iris"]
    assert 0.5 < stats["rf_r2_test"] <= 1
    assert stats["r2_scale"] == "log1p(trips_per_capita)"
    assert chart["type"] == "scatter_regression"
    iris = france_inputs[0].dropna(subset=["trips_per_capita"]).set_index("iris_code")
    _, test_ids = train_test_split(iris.index.to_numpy(), test_size=0.2, random_state=42)
    assert {point["id"] for point in chart["data"]} == set(test_ids)
    assert stats["y_true"] == [point["y"] for point in chart["data"]]
    assert stats["y_pred"] == [point["x"] for point in chart["data"]]
    for point in chart["data"]:
        assert point["y"] == round(iris.loc[point["id"], "trips_per_capita"], 4)
    for section in SHAP_SECTIONS:
        payload = france_results[section]
        assert payload["stats"]["mean_abs_shap"] == stats["mean_abs_shap"]
        assert payload["stats"]["rf_r2_test"] == stats["rf_r2_test"]
        assert payload["chart_data"]["type"] == "shap_bar"
        assert [row["name"] for row in payload["chart_data"]["features"]] == [
            row["feature"] for row in stats["mean_abs_shap"]
        ]
    assert {row["feature"] for row in stats["mean_abs_shap"]} == {
        "fedi_score", "elderly_share", "unemp_rate", "no_car_share", "urban_rural",
    }


def test_clusters_and_consensus_count_the_right_entities(france_results: dict) -> None:
    for section in ROUTE_SECTIONS:
        payload = france_results[section]
        assert payload["stats"]["n_routes"] == 321
        assert payload["stats"]["n_clusters"] == 2
        assert payload["stats"]["n_noise"] == 0
        assert {c["means"]["cross_aom_int"] for c in payload["stats"]["clusters"]} == {0, 1}
        assert payload["chart_data"]["type"] == "scatter_clusters"
        assert {point["id"] for point in payload["chart_data"]["data"]} == {
            f"nap:{i}" for i in range(321)
        }
    poverty = france_results["d6_transport_poverty"]
    assert poverty["stats"]["n_iris"] == 639
    assert poverty["stats"]["n_clusters"] == 2
    labels = [cluster["label"] for cluster in poverty["chart_data"]["clusters"]]
    assert any(label.startswith("Elderly Rural") for label in labels)
    assert any(label.startswith("Car-Free Urban") for label in labels)
    assert sum(cluster["n"] for cluster in poverty["chart_data"]["clusters"]) == 639

    anomalies = france_results["g2_anomalies"]
    stats = anomalies["stats"]
    assert stats["n_iris"] == 639
    assert stats["n_either"] == stats["n_anomalies"] + stats["n_if_only"] + stats["n_lof_only"]
    assert stats["n_anomalies"] == stats["n_flagged"] == sum(stats["type_counts"].values())
    assert 0 < stats["n_anomalies"] < stats["n_either"]
    assert {c["id"]: c["n"] for c in anomalies["chart_data"]["clusters"]} == {
        0: 639 - stats["n_either"], 1: stats["n_anomalies"],
        2: stats["n_if_only"], 3: stats["n_lof_only"],
    }


def test_reach_preserves_nulls_and_supply_features_never_enter_model(
    france_inputs: tuple[pd.DataFrame, pd.DataFrame],
) -> None:
    iris, _ = france_inputs
    absent = prepare_iris_features(iris)
    assert absent["sfca_score_norm"].isna().all()
    assert absent["reach_jobs_t_30"].isna().all()
    reach = iris[["iris_code"]].assign(
        dest_type="jobs", t_15=np.arange(len(iris)), t_30=np.nan, t_45=100.0, reason=None,
    )
    reach.loc[1, "t_15"] = 0
    reach.loc[2, "reason"] = "no_network"
    reach.loc[2, "t_15"] = np.nan
    partial = prepare_iris_features(iris, reach)
    assert partial.loc[1, "reach_jobs_t_15"] == 0
    assert pd.isna(partial.loc[2, "reach_jobs_t_15"])
    assert pd.isna(partial.loc[2, "reach_jobs_t_45"])

    # Even with complete varying sfca_score_norm, reach, and supply-derived columns,
    # none of them may leak into the RF coverage model features.
    reach_complete = reach.copy()
    reach_complete.loc[2, ["reason", "t_15"]] = [None, 2]
    reach_complete["t_30"] = np.arange(len(iris), dtype=float) * 2.0
    leaky_iris = iris.assign(
        sfca_score_norm=iris["trips_per_capita"].fillna(0.0) * 10.0 + 1.0,
        weekday_trips=iris["trips_per_capita"].fillna(0.0) * iris["population"],
    )
    baseline = build_section_results(iris, pd.DataFrame())
    with_supply = build_section_results(leaky_iris, pd.DataFrame(), reach=reach_complete)
    expected_features = {"fedi_score", "elderly_share", "unemp_rate", "no_car_share", "urban_rural"}
    for section in (*SHAP_SECTIONS, "g3_coverage_model"):
        stats = with_supply[section]["stats"]
        assert stats["n_iris"] == 639
        assert {row["name"] for row in stats["features"]} == expected_features
        assert {row["feature"] for row in stats["mean_abs_shap"]} == expected_features
        assert stats["rf_r2_test"] == pytest.approx(baseline[section]["stats"]["rf_r2_test"])


def test_supply_features_never_enter_model(
    france_inputs: tuple[pd.DataFrame, pd.DataFrame],
) -> None:
    iris, _ = france_inputs
    with_supply = iris.assign(sfca_score_norm=0.5, reach_jobs_t_15=10, weekday_trips=200)
    assert ml.model_features(with_supply) == [
        "fedi_score", "elderly_share", "unemp_rate", "no_car_share", "urban_rural",
    ]


def test_input_order_and_foreign_deciles_do_not_change_results(
    france_inputs: tuple[pd.DataFrame, pd.DataFrame], france_results: dict,
) -> None:
    iris, routes = france_inputs
    shuffled = iris.assign(imd_decile=10, fedi_decile=10).sample(frac=1, random_state=17)
    prepared = prepare_iris_features(shuffled)
    assert prepared.loc[prepared["fedi_score"].idxmax(), "fedi_decile"] == 1
    assert prepared.loc[prepared["fedi_score"].idxmin(), "fedi_decile"] == 10
    result = build_section_results(shuffled, routes.sample(frac=1, random_state=33))
    assert result["g2_anomalies"] == france_results["g2_anomalies"]
    for section in (*ROUTE_SECTIONS, "d6_transport_poverty"):
        assert result[section] == france_results[section]
    model = "g3_coverage_model"
    assert result[model]["chart_data"] == france_results[model]["chart_data"]
    assert result["g3_coverage_model"]["stats"]["rf_r2_test"] == pytest.approx(
        france_results["g3_coverage_model"]["stats"]["rf_r2_test"]
    )


def test_unavailable_features_do_not_fall_back_to_zero_or_a_dummy_target(
    france_inputs: tuple[pd.DataFrame, pd.DataFrame],
) -> None:
    iris, routes = france_inputs
    result = build_section_results(iris.drop(columns="trips_per_capita"), routes.iloc[:0])
    assert len(result) == 8
    for payload in result.values():
        chart = payload["chart_data"]
        assert chart == {} or (chart["empty_reason"] and not chart.get("data"))
    assert all(payload["stats"]["insufficient_data"] for payload in result.values())
    assert result["a8_coverage_prediction"]["stats"]["rf_r2_test"] is None
    assert result["g2_anomalies"]["stats"]["n_anomalies"] is None
    assert result["g1_route_clusters"]["stats"]["n_clusters"] is None


def test_route_clusters_resist_skewed_integer_artefacts_and_ignore_cross_aom() -> None:
    rng = np.random.default_rng(7)
    n1, n2 = 1000, 400
    # Dense bands across integer stop counts define the two archetypes.
    stops1 = rng.integers(5, 16, n1)
    len1 = rng.lognormal(mean=np.log(10), sigma=0.5, size=n1)
    len1[:25] = rng.uniform(250, 900, 25)
    stops2 = rng.integers(25, 45, n2)
    len2 = rng.lognormal(mean=np.log(45), sigma=0.4, size=n2)
    n_total = n1 + n2
    routes = pd.DataFrame({
        "route_id": [f"nap:skew:{i}" for i in range(n_total)],
        "length_km": np.concatenate([len1, len2]),
        "stop_count": np.concatenate([stops1, stops2]),
        "n_shapes": np.concatenate([rng.integers(1, 5, n1), rng.integers(5, 12, n2)]),
        "n_trips_per_day": np.concatenate([
            rng.lognormal(mean=1.5, sigma=0.6, size=n1),
            rng.lognormal(mean=3.5, sigma=0.5, size=n2),
        ]),
        "cross_aom": rng.binomial(
            1, np.concatenate([np.full(n1, 0.2), np.full(n2, 0.8)])
        ).astype(bool),
    })
    res = build_section_results(pd.DataFrame(columns=["iris_code", "trips_per_capita"]), routes)
    g1 = res["g1_route_clusters"]["stats"]
    assert g1["n_routes"] == n_total
    # Must find genuine archetypes (2 here), not one cluster per integer stop count.
    assert g1["n_clusters"] == 2
    assert all(0.0 < c["means"]["cross_aom_int"] < 1.0 for c in g1["clusters"])

    # Flipping cross_aom must change only reported cross_aom_int means, not cluster membership.
    flipped = routes.assign(cross_aom=~routes["cross_aom"])
    empty_iris = pd.DataFrame(columns=["iris_code", "trips_per_capita"])
    res_flipped = build_section_results(empty_iris, flipped)
    assert res_flipped["g1_route_clusters"]["chart_data"]["data"] == (
        res["g1_route_clusters"]["chart_data"]["data"]
    )


def test_route_clusters_not_one_per_stop_count() -> None:
    rng = np.random.default_rng(0)
    stops = np.clip(rng.lognormal(2.5, 0.7, 2000).astype(int), 2, 60)
    routes = pd.DataFrame({"length_km": rng.lognormal(2.5, 0.9, len(stops)), "stop_count": stops})
    labels = ml.route_clusters(routes)
    assert 2 <= len(set(labels) - {-1}) <= 15
    with_optional = routes.assign(n_shapes=pd.NA, n_trips_per_day=stops, cross_aom=pd.NA)
    with_optional.loc[0, "n_trips_per_day"] = np.nan
    np.testing.assert_array_equal(ml.route_clusters(with_optional), labels)


def test_route_clusters_use_exactly_log_length_and_log_stop_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = pd.DataFrame({
        "length_km": np.linspace(1, 30, 120),
        "stop_count": np.arange(2, 122),
        "n_shapes": np.arange(1, 121),
        "n_trips_per_day": np.arange(100, 220),
    })
    real_cluster = ml.cluster_lsoas_hdbscan

    def check_features(features: np.ndarray, **kwargs: int) -> np.ndarray:
        np.testing.assert_allclose(
            features, np.log1p(routes[["length_km", "stop_count"]].to_numpy()),
        )
        return real_cluster(features, **kwargs)

    monkeypatch.setattr(ml, "cluster_lsoas_hdbscan", check_features)
    labels = ml.route_clusters(routes)
    routes.loc[0, ["n_shapes", "n_trips_per_day"]] = np.nan
    np.testing.assert_array_equal(ml.route_clusters(routes), labels)


def test_route_cluster_ids_are_stable_under_shuffling() -> None:
    routes = pd.DataFrame({"length_km": 10.0, "stop_count": np.repeat([5, 15, 30], 120)})
    shuffled = routes.sample(frac=1, random_state=9)
    shuffled_labels = pd.Series(ml.route_clusters(shuffled), index=shuffled.index)
    expected = np.repeat([0, 1, 2], 120)
    np.testing.assert_array_equal(shuffled_labels.sort_index(), expected)
    np.testing.assert_array_equal(ml.route_clusters(routes), expected)


def test_national_and_scoped_coverage_share_missing_predictor_eligibility(
    france_inputs: tuple[pd.DataFrame, pd.DataFrame],
) -> None:
    iris = france_inputs[0].drop(columns="unemp_rate").copy()
    iris.loc[1, "no_car_share"] = np.nan
    national = build_section_results(iris, pd.DataFrame())["g3_coverage_model"]["stats"]
    scoped = build_filtered_coverage_sections(iris)["g3_coverage_model"]["stats"]
    assert national["n_iris"] == scoped["n_iris"] == 638
    for stats in (national, scoped):
        assert stats["r2"] > 0.5
        assert {row["name"] for row in stats["features"]} == {
            "fedi_score", "elderly_share", "no_car_share", "urban_rural",
        }


@pytest.mark.parametrize("flag", ["cross_aom", "cross_aom_int"])
def test_unknown_aom_metadata_does_not_change_route_membership(
    france_inputs: tuple[pd.DataFrame, pd.DataFrame], flag: str,
) -> None:
    _, routes = france_inputs
    iris = pd.DataFrame()
    known = build_section_results(iris, routes.assign(cross_aom=routes["cross_aom"].fillna(True)))
    unknown = build_section_results(iris, routes.drop(columns="cross_aom").assign(**{flag: pd.NA}))
    for section in ROUTE_SECTIONS:
        assert unknown[section]["stats"]["n_routes"] == len(routes)
        assert unknown[section]["chart_data"]["data"] == known[section]["chart_data"]["data"]
        for cluster in unknown[section]["stats"]["clusters"]:
            assert cluster["means"]["cross_aom_int"] is None
            assert "unavailable" in cluster["description"]
    json.dumps(unknown, allow_nan=False)


def test_filtered_coverage_sections_use_out_of_fold_fit_without_leakage(
    france_inputs: tuple[pd.DataFrame, pd.DataFrame],
) -> None:
    iris, _ = france_inputs
    leaky = iris.assign(sfca_score_norm=iris["trips_per_capita"].fillna(0.0) * 50.0)
    filtered = build_filtered_coverage_sections(leaky)
    assert set(filtered) == {*SHAP_SECTIONS, "g3_coverage_model"}
    g3 = filtered["g3_coverage_model"]
    assert g3["stats"]["n_iris"] == 639
    assert g3["stats"]["r2_scale"] == "log1p(trips_per_capita)"
    assert 0.5 < g3["stats"]["r2"] <= 1.0
    assert g3["stats"]["rf_r2_test"] == g3["stats"]["r2"]
    assert len(g3["stats"]["y_true"]) == 639
    assert len(g3["stats"]["y_pred"]) == 639
    expected_features = {"fedi_score", "elderly_share", "unemp_rate", "no_car_share", "urban_rural"}
    assert {row["name"] for row in g3["stats"]["features"]} == expected_features
    assert g3["chart_data"]["type"] == "scatter_regression"

    # Pure noise must not look explained out-of-fold.
    noisy = iris.assign(trips_per_capita=np.random.default_rng(11).uniform(0, 2, len(iris)))
    noisy_fit = build_filtered_coverage_sections(noisy)
    assert noisy_fit["g3_coverage_model"]["stats"]["r2"] < 0.05


def test_small_filter_reports_unavailable_not_national(
    france_inputs: tuple[pd.DataFrame, pd.DataFrame],
) -> None:
    iris, _ = france_inputs
    small = iris.iloc[:40].copy()
    small.loc[1, "fedi_score"] = np.nan
    sections = build_filtered_coverage_sections(small)
    for section in (*SHAP_SECTIONS, "g3_coverage_model"):
        stats = sections[section]["stats"]
        assert stats["insufficient_data"] is True
        assert "IRIS" in stats["reason"]
        assert stats["n_iris"] == 38
        assert stats["r2"] is stats["rf_r2_test"] is None
        assert stats["features"] is stats["mean_abs_shap"] is None
        assert stats["top_feature"] is stats["top_importance"] is stats["n_features"] is None
        assert sections[section]["chart_data"] == {}
    model_stats = sections["g3_coverage_model"]["stats"]
    assert model_stats["y_true"] is model_stats["y_pred"] is None

    scoped = ml.coverage_section(small, scope=("corse", "rural"))
    national = ml.coverage_section(iris, scope=("all", "all"))
    assert scoped["r2"] is None and "IRIS" in scoped["reason"]
    assert scoped["n"] == 38 and scoped["importance"] == []
    assert national["r2"] > 0.5 and national["reason"] is None
    assert national["n"] == 639 and len(national["importance"]) == 5


def test_anomalies_include_elderly_and_no_car_shares_and_flag_elderly_car_free_outlier() -> None:
    rng = np.random.default_rng(123)
    n = 395
    # Normal bulk spans low-to-moderate trips_per_capita (0.005..2.0) so a 0.008 row is not
    # isolated on trips_per_capita alone, only when elderly_share and no_car_share enter IF+LOF.
    bulk = pd.DataFrame({
        "iris_code": [f"75001{i:04d}" for i in range(n)],
        "fedi_score": rng.normal(0.0, 0.3, n),
        "elderly_share": rng.normal(0.18, 0.02, n).clip(0.05, 0.30),
        "unemp_rate": rng.uniform(0.05, 0.12, n),
        "no_car_share": rng.normal(0.20, 0.03, n).clip(0.05, 0.35),
        "urban_rural": "rural",
        "trips_per_capita": rng.uniform(0.005, 2.0, n),
        "sqi": rng.normal(30.0, 3.0, n),
        "stops_per_1k": rng.normal(2.5, 0.3, n),
        "population": rng.integers(800, 1400, n),
    })
    outliers = pd.DataFrame({
        "iris_code": [f"75009{i:04d}" for i in range(5)],
        "fedi_score": 0.0,
        "elderly_share": 0.72,
        "unemp_rate": 0.08,
        "no_car_share": 0.88,
        "urban_rural": "rural",
        "trips_per_capita": 0.008,
        "sqi": 30.0,
        "stops_per_1k": 2.5,
        "population": 1100,
    })
    iris = pd.concat([bulk, outliers], ignore_index=True)
    res = build_section_results(iris, pd.DataFrame())
    anom = res["g2_anomalies"]
    assert "policy_failure_elderly_no_service" in anom["stats"]["type_counts"]
    points = {p["id"]: p["cluster"] for p in anom["chart_data"]["data"]}
    assert all(points[f"75009{i:04d}"] == 1 for i in range(5))
