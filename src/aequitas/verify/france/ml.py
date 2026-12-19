"""Cluster assignment and SHAP additivity for one IRIS, recomputed from the stored ML tables."""

from math import fsum

import duckdb

from aequitas.verify.compare import Check, close, number

FIELDS = ("nearest_centroid_cluster", "shap_additivity")
CLUSTER_TABLES = (
    "ml_iris_cluster_transform", "ml_iris_cluster_centroids", "ml_iris_cluster_assignment",
)
SHAP_TABLE = "ml_iris_shap"
SHAP_TOLERANCE = 1e-8
# The model codes the density class as a number.
URBAN_CODES = {"urban": 1.0, "rural": 0.0}


def _missing_tables(db: duckdb.DuckDBPyConnection, names: tuple[str, ...]) -> list[str]:
    present = {
        row[0] for row in db.execute("SELECT table_name FROM information_schema.tables").fetchall()
    }
    return [name for name in names if name not in present]


def _feature(inputs: dict[str, object], name: str) -> float | None:
    value = inputs.get(name)
    if name == "urban_rural":
        return URBAN_CODES.get(value) if isinstance(value, str) else None
    return number(value)


def _cluster(
    db: duckdb.DuckDBPyConnection, metric: str, iris_code: str, inputs: dict[str, object],
) -> Check:
    def unverified(detail: str) -> Check:
        return Check("c", metric, "UNVERIFIED", detail=detail)

    def fail(detail: str) -> Check:
        return Check("c", metric, "FAIL", detail=detail)

    if missing := _missing_tables(db, CLUSTER_TABLES):
        return unverified(f"The warehouse has no {', '.join(missing)} table.")
    assigned = db.execute(
        "SELECT cluster FROM ml_iris_cluster_assignment WHERE mode = 'bus' AND iris_code = ?",
        [iris_code],
    ).fetchall()
    if not assigned:
        return unverified(f"No stored bus cluster assignment for IRIS {iris_code}.")
    if len(assigned) != 1 or assigned[0][0] is None:
        return fail(f"Expected one stored bus cluster for IRIS {iris_code}.")
    stored = int(assigned[0][0])
    if stored == -1:
        return unverified(
            "HDBSCAN labels this IRIS as noise (-1), so no centroid defines its assignment."
        )
    transform = db.execute(
        "SELECT feature, mean, scale FROM ml_iris_cluster_transform "
        "WHERE mode = 'bus' ORDER BY position"
    ).fetchall()
    features = [row[0] for row in transform]
    if not features or len(features) != len(set(features)):
        return fail("The stored bus transform needs one row for each feature.")
    values = {name: _feature(inputs, name) for name in features}
    if unknown := [name for name, value in values.items() if value is None]:
        return unverified(f"The worksheet has no raw input for {', '.join(unknown)}.")
    scaled = {}
    for name, mean, scale in transform:
        centre, spread = number(mean), number(scale)
        if centre is None or not spread:
            return fail(f"The stored mean or scale for {name} is unusable.")
        scaled[name] = (values[name] - centre) / spread
    centroids: dict[int, dict[str, float | None]] = {}
    rows = db.execute(
        "SELECT cluster, feature, value FROM ml_iris_cluster_centroids "
        "WHERE mode = 'bus' AND cluster <> -1"
    ).fetchall()
    for cluster, name, value in rows:
        centroid = centroids.setdefault(int(cluster), {})
        if name in centroid:
            return fail(f"Cluster {cluster} repeats the centroid value for {name}.")
        centroid[name] = number(value)
    if not centroids or any(
        centroid.keys() != scaled.keys() or None in centroid.values()
        for centroid in centroids.values()
    ):
        return fail("Every stored centroid needs a value for each transform feature.")
    nearest = min(
        sorted(centroids),
        key=lambda cluster: fsum(
            (value - centroids[cluster][name]) ** 2 for name, value in scaled.items()
        ),
    )
    return Check(
        "c", metric, "PASS" if nearest == stored else "FAIL", stored, nearest, 0,
        "Nearest stored centroid from the worksheet inputs and the stored mean and scale.",
    )


def _shap(db: duckdb.DuckDBPyConnection, metric: str, iris_code: str) -> Check:
    if _missing_tables(db, (SHAP_TABLE,)):
        return Check(
            "c", metric, "UNVERIFIED", detail=f"The warehouse has no {SHAP_TABLE} table.",
        )
    result = db.execute(
        f"SELECT * FROM {SHAP_TABLE} WHERE mode = 'bus' AND iris_code = ?", [iris_code],
    )
    columns = [column[0] for column in result.description]
    rows = [dict(zip(columns, row, strict=True)) for row in result.fetchall()]
    if not rows:
        return Check(
            "c", metric, "UNVERIFIED", detail=f"No stored bus SHAP row for IRIS {iris_code}.",
        )
    contributions = [column for column in columns if column.startswith("shap_")]
    checks = []
    for row in rows:
        terms = [number(row[column]) for column in ("baseline_log1p", *contributions)]
        prediction = number(row["prediction_log1p"])
        if not contributions or prediction is None or None in terms:
            return Check(
                "c", metric, "FAIL",
                detail=f"The SHAP row for fold {row['fold']} is incomplete.",
            )
        total = fsum(terms)
        checks.append(Check(
            "c", metric, "PASS" if close(total, prediction, SHAP_TOLERANCE) else "FAIL",
            total, prediction, SHAP_TOLERANCE,
            f"Baseline plus {len(contributions)} contributions against the fold "
            f"{row['fold']} prediction, on the log1p scale.",
        ))
    return next((check for check in checks if check.status == "FAIL"), checks[0])


def ml_checks(
    db: duckdb.DuckDBPyConnection, sample_id: str, iris_code: str, inputs: dict[str, object],
) -> list[Check]:
    """Check both ML rows; `inputs` are the worksheet values taken from the raw files."""
    cluster_metric, shap_metric = (f"ml/{sample_id}:{field}" for field in FIELDS)
    return [
        _cluster(db, cluster_metric, iris_code, inputs),
        _shap(db, shap_metric, iris_code),
    ]
