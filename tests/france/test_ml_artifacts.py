"""FR-03f: stored cluster and SHAP artifacts let a verifier recompute both ML checks."""

import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest
from sklearn.preprocessing import StandardScaler

from aequitas.france import ml
from aequitas.france.warehouse import build_france_warehouse

CLUSTER_FEATURES = ["fedi_score", "elderly_share", "no_car_share", "sqi", "trips_per_capita"]
SHAP_FEATURES = ["fedi_score", "elderly_share", "unemp_rate", "no_car_share", "urban_rural"]
SHAP_COLUMNS = [f"shap_{feature}" for feature in SHAP_FEATURES]
TABLES = (
    "ml_iris_cluster_transform",
    "ml_iris_cluster_centroids",
    "ml_iris_cluster_assignment",
    "ml_iris_shap",
)


def _areas(n: int = 640) -> pd.DataFrame:
    rng = np.random.default_rng(658)
    rural = np.arange(n) < n // 2
    trips = rng.uniform(0.1, 1.5, n) + np.where(rural, 0, 5.0)
    areas = pd.DataFrame({
        "iris_code": [f"75000{i:04d}" for i in range(n)],
        "com": "75000", "region": "bretagne", "name": "x", "lat": 48.0, "lon": 2.0,
        "fedi_score": rng.normal(0, 0.4, n) + np.where(rural, 5, 0),
        "fedi_decile": rng.integers(1, 11, n),
        "elderly_share": rng.uniform(0.01, 0.05, n) + np.where(rural, 0.25, 0.08),
        "unemp_rate": rng.uniform(0.03, 0.17, n),
        "no_car_share": rng.uniform(0.07, 0.20, n) + np.where(rural, 0, 0.55),
        "urban_rural": np.where(rural, "rural", "urban"),
        "trips_per_capita": trips,
        "sqi": trips * 10 + rng.uniform(0, 5, n),
        "stops_per_1k": np.where(rural, 0.1, 5) + rng.uniform(0, 3, n),
        "population": rng.integers(200, 3500, n),
    })
    areas.loc[0, "trips_per_capita"] = np.nan
    return areas


@pytest.fixture(scope="module")
def areas() -> pd.DataFrame:
    return _areas()


@pytest.fixture(scope="module")
def artifacts(areas: pd.DataFrame) -> dict[str, pd.DataFrame]:
    return ml.build_ml_artifacts(areas.sample(frac=1, random_state=3))


def test_cluster_artifacts_recompute_the_published_assignment(
    areas: pd.DataFrame, artifacts: dict[str, pd.DataFrame],
) -> None:
    assignment = artifacts["ml_iris_cluster_assignment"].set_index("iris_code")["cluster"]
    complete = areas.dropna(subset=CLUSTER_FEATURES).set_index("iris_code")
    assert assignment.index.tolist() == complete.index.tolist()
    published = ml.build_section_results(areas, pd.DataFrame())["d6_transport_poverty"]
    assert assignment.value_counts().to_dict() == {
        cluster["id"]: cluster["n"] for cluster in published["stats"]["clusters"]
    }

    transform = artifacts["ml_iris_cluster_transform"].set_index("feature")
    assert transform.index.tolist() == CLUSTER_FEATURES
    scaler = StandardScaler().fit(complete[CLUSTER_FEATURES].to_numpy())
    np.testing.assert_allclose(transform["mean"], scaler.mean_)
    np.testing.assert_allclose(transform["scale"], scaler.scale_)

    centroids = artifacts["ml_iris_cluster_centroids"].pivot(
        index="cluster", columns="feature", values="value",
    )[CLUSTER_FEATURES]
    assert centroids.index.tolist() == sorted(set(assignment) - {-1})
    scaled = (complete[CLUSTER_FEATURES] - transform["mean"]) / transform["scale"]
    np.testing.assert_allclose(centroids, scaled.groupby(assignment).mean().loc[centroids.index])
    # The two groups are far apart, so nearest centroid agrees with every clustered row.
    distance = ((scaled.to_numpy()[:, None, :] - centroids.to_numpy()[None]) ** 2).sum(axis=2)
    nearest = pd.Series(centroids.index[distance.argmin(axis=1)], index=scaled.index)
    clustered = assignment.ne(-1)
    assert nearest[clustered].tolist() == assignment[clustered].tolist()


def test_signed_shap_adds_up_to_the_published_out_of_fold_prediction(
    areas: pd.DataFrame, artifacts: dict[str, pd.DataFrame],
) -> None:
    shap = artifacts["ml_iris_shap"]
    assert shap.columns.tolist() == [
        "iris_code", "fold", "baseline_log1p", "prediction_log1p", *SHAP_COLUMNS,
    ]
    assert shap["iris_code"].tolist() == areas["iris_code"].iloc[1:].tolist()
    assert sorted(shap["fold"].unique()) == [0, 1, 2, 3, 4]
    total = shap["baseline_log1p"] + shap[SHAP_COLUMNS].sum(axis=1)
    np.testing.assert_allclose(total, shap["prediction_log1p"], rtol=0, atol=1e-8)
    assert shap[SHAP_COLUMNS].lt(0).any().any()

    published = ml.build_filtered_coverage_sections(areas)["g3_coverage_model"]
    np.testing.assert_array_equal(
        np.round(np.expm1(shap["prediction_log1p"]), 4),
        [point["x"] for point in published["chart_data"]["data"]],
    )
    # Fewer than 1,000 rows per fold, so published importance uses every stored row.
    means = shap[SHAP_COLUMNS].abs().groupby(shap["fold"]).mean().mean()
    for row in published["stats"]["mean_abs_shap"]:
        assert means[f"shap_{row['feature']}"] == pytest.approx(row["mean_abs_shap"])


def test_absent_predictor_has_a_null_shap_column(areas: pd.DataFrame) -> None:
    shap = ml.build_ml_artifacts(areas.drop(columns="unemp_rate"))["ml_iris_shap"]
    assert len(shap) == 639
    assert shap["shap_unemp_rate"].isna().all()
    assert shap["shap_fedi_score"].notna().all()


@pytest.mark.parametrize("n", [0, 40])
def test_too_few_rows_give_empty_tables_with_columns(areas: pd.DataFrame, n: int) -> None:
    result = ml.build_ml_artifacts(areas.iloc[:n])
    assert set(result) == set(TABLES)
    for name in ("ml_iris_cluster_centroids", "ml_iris_cluster_assignment", "ml_iris_shap"):
        assert result[name].empty
        assert len(result[name].columns) >= 2


def test_warehouse_persists_artifacts_per_mode(areas: pd.DataFrame, tmp_path: Path) -> None:
    path = build_france_warehouse({"bus": areas, "all": areas}, tmp_path / "france.duckdb")
    with duckdb.connect(str(path), read_only=True) as conn:
        for name in TABLES:
            modes = conn.execute(f"SELECT DISTINCT mode FROM {name} ORDER BY mode").fetchall()
            assert modes == [("all",), ("bus",)], name
        stored = conn.execute(
            "SELECT cluster, count(*) FROM ml_iris_cluster_assignment "
            "WHERE mode = 'bus' GROUP BY cluster"
        ).fetchall()
        (stats,) = conn.execute(
            "SELECT stats FROM section_results WHERE section_id = 'd6_transport_poverty' "
            "AND region = 'all' AND urban_rural = 'all' AND mode = 'bus'"
        ).fetchone()
        (rows, error) = conn.execute(
            "SELECT count(*), max(abs(baseline_log1p + shap_fedi_score + shap_elderly_share "
            "+ shap_unemp_rate + shap_no_car_share + shap_urban_rural - prediction_log1p)) "
            "FROM ml_iris_shap WHERE mode = 'bus'"
        ).fetchone()
    assert dict(stored) == {c["id"]: c["n"] for c in json.loads(stats)["clusters"]}
    assert rows == 639
    assert error < 1e-8
