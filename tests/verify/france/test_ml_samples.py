from collections.abc import Iterator

import duckdb
import pytest

from aequitas.verify.france.ml import ml_checks

INPUTS = {"elderly_share": 0.3, "urban_rural": "urban"}


@pytest.fixture
def db() -> Iterator[duckdb.DuckDBPyConnection]:
    connection = duckdb.connect()
    connection.execute("""
        CREATE TABLE ml_iris_cluster_transform AS SELECT * FROM (VALUES
            ('bus', 'elderly_share', 0, 0.2, 0.1), ('bus', 'urban_rural', 1, 0.5, 0.5)
        ) t(mode, feature, position, mean, scale);
        CREATE TABLE ml_iris_cluster_centroids AS SELECT * FROM (VALUES
            ('bus', 0, 'elderly_share', 1.0), ('bus', 0, 'urban_rural', 1.0),
            ('bus', 1, 'elderly_share', -1.0), ('bus', 1, 'urban_rural', -1.0)
        ) t(mode, cluster, feature, value);
        CREATE TABLE ml_iris_cluster_assignment AS
            SELECT 'bus' AS mode, 'a' AS iris_code, 0 AS cluster;
        CREATE TABLE ml_iris_shap AS SELECT 'bus' AS mode, 'a' AS iris_code, 2 AS fold,
            0.5 AS baseline_log1p, 0.75::DOUBLE AS prediction_log1p,
            0.5 AS shap_elderly_share, -0.25 AS shap_urban_rural;
    """)
    yield connection
    connection.close()


def _results(db: duckdb.DuckDBPyConnection, inputs: dict = INPUTS) -> dict[str, str]:
    return {
        check.metric.split(":")[1]: check.status for check in ml_checks(db, "a", "a", inputs)
    }


def test_matching_artifacts_pass(db: duckdb.DuckDBPyConnection) -> None:
    assert _results(db) == {"nearest_centroid_cluster": "PASS", "shap_additivity": "PASS"}


def test_wrong_assignment_and_residual_fail(db: duckdb.DuckDBPyConnection) -> None:
    db.execute("""
        UPDATE ml_iris_cluster_assignment SET cluster = 1;
        UPDATE ml_iris_shap SET prediction_log1p = 0.7500001;
    """)
    assert _results(db) == {"nearest_centroid_cluster": "FAIL", "shap_additivity": "FAIL"}


def test_noise_and_missing_input_stay_unverified(db: duckdb.DuckDBPyConnection) -> None:
    assert _results(db, {"elderly_share": 0.3})["nearest_centroid_cluster"] == "UNVERIFIED"
    db.execute("UPDATE ml_iris_cluster_assignment SET cluster = -1")
    check = ml_checks(db, "a", "a", INPUTS)[0]
    assert check.status == "UNVERIFIED"
    assert "noise" in check.detail


def test_missing_tables_stay_unverified() -> None:
    with duckdb.connect() as connection:
        checks = ml_checks(connection, "a", "a", INPUTS)
    assert [check.status for check in checks] == ["UNVERIFIED", "UNVERIFIED"]
    assert "ml_iris_cluster_transform" in checks[0].detail
    assert "ml_iris_shap" in checks[1].detail
