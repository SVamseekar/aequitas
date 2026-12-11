"""Build the eight FR-4 section payloads from FR-1 IRIS and FR-2 route tables."""

from copy import deepcopy
from typing import Any

import numpy as np
import pandas as pd
from joblib import parallel_config
from sklearn.ensemble import RandomForestRegressor
from sklearn.model_selection import KFold, train_test_split
from sklearn.preprocessing import StandardScaler

from aequitas.analytics.coverage_model import (
    MIN_FEATURES,
    MIN_LEAF,
    MIN_ROWS,
    N_FOLDS,
    CoverageFit,
    fit_coverage_model,
    shap_importance_reason,
)
from aequitas.analytics.ml_anomaly import detect_anomalies
from aequitas.analytics.ml_clustering import cluster_lsoas_hdbscan
from aequitas.analytics.ml_prediction import (
    compute_shap_importance,
    fit_jobs,
    train_coverage_model,
)
from aequitas.analytics.reach import CUTOFFS_MIN
from aequitas.france.destinations import DEST_TYPES
from aequitas.france.process import fedi_decile_from_score
from aequitas.intelligence.chart_data_builder import (
    build_scatter_clusters,
    build_scatter_regression,
)
from aequitas.intelligence.section_registry import SECTION_REGISTRY
from aequitas.warehouse.chart_dispatch import _build_shap_bar
from aequitas.warehouse.stats_builders.ml_clusters import build_ml_clusters_stats

_SHAP_SECTIONS = ("a8_coverage_prediction", "d8_feature_importance", "g4_shap")
_ROUTE_SECTIONS = ("c6_route_archetypes", "g1_route_clusters")
_MODEL_SECTION = "g3_coverage_model"
_IRIS_SECTION = "d6_transport_poverty"
_ANOMALY_SECTION = "g2_anomalies"
_TARGET = "trips_per_capita"
_IRIS_MODEL = ("fedi_score", "elderly_share", "unemp_rate", "no_car_share", "urban_rural")
_IRIS_CLUSTER = ("fedi_score", "elderly_share", "no_car_share", "sqi", _TARGET)
# Align with England 04d (imd_score, nocar_pct, elderly_pct, service_quality_index,
# trips_per_capita, dist_nearest_stop_m): disability_pct is omitted because FR-1 has
# no IRIS-level disability series, and stops_per_1k proxies stop access (nearest_stop_m
# is not guaranteed on sections.py's areas schema).
_ANOMALY = ("fedi_score", "no_car_share", "elderly_share", "sqi", _TARGET, "stops_per_1k")
_ROUTE_CLUSTER = ("length_km", "stop_count")
_REACH_COUNTS = tuple(f"t_{minutes}" for minutes in CUTOFFS_MIN)
_REACH_COLUMNS = tuple(f"reach_{dest}_{count}" for dest in DEST_TYPES for count in _REACH_COUNTS)
_SUPPLY_COLUMNS = ("sfca_score_norm", *_REACH_COLUMNS)
_MIN_CLUSTER_SIZE = 100
_ROUTE_MIN_SAMPLES = 20
_ROUTE_CLUSTER_SHARE = 0.015
_MAX_SCATTER_POINTS = 2000
_LOF_NEIGHBORS = 20
_TEST_SIZE = 0.2

SectionPayload = dict[str, Any]


def _ordered(frame: pd.DataFrame, key: str) -> pd.DataFrame:
    if frame.empty:
        return frame.reindex(columns=frame.columns.union([key], sort=False))
    if key not in frame or frame[key].isna().any() or frame[key].duplicated().any():
        raise ValueError(f"{key} must be present and unique per row")
    return frame.sort_values(key).reset_index(drop=True)


def _numeric(frame: pd.DataFrame, columns: tuple[str, ...]) -> pd.DataFrame:
    values = frame.reindex(columns=columns).apply(pd.to_numeric, errors="coerce")
    return values.astype(float).replace([np.inf, -np.inf], np.nan)


def _iris_numeric(frame: pd.DataFrame, columns: tuple[str, ...]) -> pd.DataFrame:
    values = _numeric(frame, columns)
    if "urban_rural" in frame:
        mapped = frame["urban_rural"].map({"rural": 0.0, "urban": 1.0})
        values["urban_rural"] = mapped.fillna(values["urban_rural"])
    return values


def model_features(frame: pd.DataFrame) -> list[str]:
    """Return the available demographic and geographic predictors for France."""
    return _iris_numeric(frame, _IRIS_MODEL).dropna(axis="columns", how="all").columns.tolist()


def _eligible_iris_coverage(areas: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    """Select observed predictors and complete rows with a nonnegative target."""
    prepared = _iris_numeric(areas, (*_IRIS_MODEL, _TARGET)).join(areas["iris_code"])
    prepared = prepared.loc[prepared[_TARGET].ge(0)]
    features = prepared[list(_IRIS_MODEL)].dropna(axis="columns", how="all").columns.tolist()
    return prepared.dropna(subset=features), features


def prepare_iris_features(
    iris: pd.DataFrame, reach: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Prepare national IRIS rows and optionally join FR-3 counts by IRIS and destination.

    The reach input is the long FR-3 table for the same scope and vintage.
    Unobserved counts remain null. A routed count of zero remains zero.
    """
    areas = _ordered(iris, "iris_code")
    columns = tuple(dict.fromkeys((*_IRIS_MODEL, *_IRIS_CLUSTER, *_ANOMALY, *_SUPPLY_COLUMNS)))
    features = _iris_numeric(areas, columns)
    areas = areas[["iris_code"]].join(features)
    areas["fedi_decile"] = fedi_decile_from_score(areas["fedi_score"])
    if reach is not None and not reach.empty:
        reach = reach.loc[reach["dest_type"].isin(DEST_TYPES)].reset_index(drop=True)
        counts = reach[["iris_code", "dest_type"]].copy()
        counts = counts.join(_numeric(reach, _REACH_COUNTS).where(lambda x: x.ge(0)))
        if "reason" in reach.columns:
            counts.loc[reach["reason"].notna(), list(_REACH_COUNTS)] = np.nan
        wide = counts.pivot(index="iris_code", columns="dest_type", values=list(_REACH_COUNTS))
        wide.columns = [f"reach_{dest}_{count}" for count, dest in wide.columns]
        areas[list(_REACH_COLUMNS)] = wide.reindex(
            index=areas["iris_code"], columns=_REACH_COLUMNS,
        ).to_numpy()
    return areas


def _unavailable(reason: str, **stats: object) -> SectionPayload:
    return {
        "stats": {**stats, "insufficient_data": True, "reason": reason},
        "chart_data": {},
    }


def _unclustered(section: str, reason: str, **stats: object) -> SectionPayload:
    """England's scatter_clusters keys with an empty_reason, and a reason for the empty list."""
    payload = _unavailable(reason, **stats, clusters=[])
    payload["stats"]["unavailable"] = {"clusters": reason}
    payload["chart_data"] = {
        "type": "scatter_clusters",
        "title": SECTION_REGISTRY[section].title,
        "data": [],
        "clusters": [],
        "empty_reason": reason,
    }
    return payload


def _model_sections(areas: pd.DataFrame, random_state: int) -> dict[str, SectionPayload]:
    eligible, features = _eligible_iris_coverage(areas)
    n = len(eligible)
    reason = None
    if n < MIN_ROWS or eligible[_TARGET].nunique() < 2:
        reason = f"Coverage prediction needs at least {MIN_ROWS} complete IRIS and varying service."
    elif len(features) < MIN_FEATURES:
        reason = (
            f"Coverage prediction needs at least {MIN_FEATURES} demographic or geographic features."
        )
    if reason:
        return {
            section: _unavailable(
                reason,
                n_iris=n, r2=None, rf_r2_test=None, features=None, mean_abs_shap=None,
            )
            for section in (*_SHAP_SECTIONS, _MODEL_SECTION)
        }

    # Never add sfca_score_norm, reach_*, or supply-derived columns to X (target leakage).
    X = eligible[features]
    y = eligible[_TARGET]
    model, metrics = train_coverage_model(
        X, y.to_numpy(), test_size=_TEST_SIZE, random_state=random_state,
    )
    # Use the same split as the shared trainer for SHAP and the held-out fit scatter.
    _, test_index = train_test_split(
        X.index.to_numpy(), test_size=_TEST_SIZE, random_state=random_state,
    )
    X_test = X.loc[test_index]
    importance = compute_shap_importance(model, X_test, random_state=random_state)
    features = [
        {"name": row.feature, "importance": float(row.mean_abs_shap)}
        for row in importance.itertuples(index=False)
    ]
    actual = y.loc[test_index]
    r2 = metrics["r2_test"] if actual.nunique() > 1 else None
    stats = {
        "n_iris": n,
        "n_train": metrics["n_train"],
        "n_test": metrics["n_test"],
        "r2": r2,
        "rf_r2_test": r2,
        "r2_scale": "log1p(trips_per_capita)",
        "features": features,
        "mean_abs_shap": importance.to_dict("records"),
        "n_features": len(features),
    }
    results = _coverage_payloads(
        stats,
        eligible.loc[test_index, ["iris_code"]].assign(
            actual=actual, predicted=np.expm1(model.predict(X_test)),
        ),
        random_state,
    )
    return results


def _coverage_payloads(
    stats: dict[str, Any], pairs: pd.DataFrame, random_state: int,
) -> dict[str, SectionPayload]:
    features = stats["features"]
    reason = shap_importance_reason(feature["importance"] for feature in features)
    top = features[0] if reason is None else {}
    stats.update(top_feature=top.get("name"), top_importance=top.get("importance"))
    if reason:
        stats["reason"] = reason
    results = {
        section: {
            "stats": deepcopy(stats),
            "chart_data": {"empty_reason": reason} if reason else _build_shap_bar(section, stats),
        }
        for section in _SHAP_SECTIONS
    }
    if len(pairs) > _MAX_SCATTER_POINTS:
        rng = np.random.default_rng(random_state)
        keep = np.sort(rng.choice(len(pairs), _MAX_SCATTER_POINTS, replace=False))
        pairs = pairs.iloc[keep]
    chart: dict = {}
    if pairs["predicted"].nunique() > 1 and pairs["actual"].nunique() > 1:
        chart = build_scatter_regression(
            pairs, "predicted", "actual", "iris_code", SECTION_REGISTRY[_MODEL_SECTION].title,
            "Predicted trips per capita (held out)", "Observed trips per capita",
        )
    model_stats = deepcopy(stats)
    model_stats["y_true"] = [point["y"] for point in chart["data"]] if chart else None
    model_stats["y_pred"] = [point["x"] for point in chart["data"]] if chart else None
    if not chart and not reason:
        model_stats["reason"] = "The held-out predictions or observations do not vary."
    results[_MODEL_SECTION] = {"stats": model_stats, "chart_data": chart}
    return results


def _fit_iris_coverage(
    areas: pd.DataFrame, *, min_rows: int = MIN_ROWS, random_state: int = 42,
) -> tuple[CoverageFit, pd.DataFrame]:
    if "iris_code" not in areas:
        areas = areas.assign(iris_code=np.arange(len(areas)))
    ordered = _ordered(areas, "iris_code")
    complete, features = _eligible_iris_coverage(ordered)
    fit = fit_coverage_model(
        complete, features=features, min_rows=min_rows, random_state=random_state,
    )
    return fit, complete


def coverage_section(frame: pd.DataFrame, scope: tuple[str, str]) -> SectionPayload:
    """Summarise the out-of-fold fit for the supplied (region, urban/rural) slice."""
    fit, _ = _fit_iris_coverage(frame)
    region, area_type = scope
    return {
        "r2": fit.r2,
        "reason": f"{fit.reason} ({region}, {area_type})" if fit.reason else None,
        "importance": [{"name": name, "importance": value} for name, value in fit.importance],
        "n": fit.n_lsoas,
    }


def build_filtered_coverage_sections(
    areas: pd.DataFrame,
    *,
    min_rows: int = MIN_ROWS,
    random_state: int = 42,
) -> dict[str, SectionPayload]:
    """Fit 5-fold out-of-fold RF + SHAP on one filter's IRIS rows via ``fit_coverage_model``.

    Wiring signature for ``france/sections.py`` (per ``(region, urban_rural)`` slice)::

        ml.build_filtered_coverage_sections(scoped, min_rows=MIN_ROWS, random_state=42)

    Uses only French demographic/geographic features (``_IRIS_MODEL``) so ``sfca_score_norm``
    and ``reach_*`` never enter. Insufficient filters return null metrics with ``reason``.
    """
    fit, prepared = _fit_iris_coverage(areas, min_rows=min_rows, random_state=random_state)
    if fit.reason is not None:
        return {
            section: _unavailable(
                fit.reason,
                n_iris=fit.n_lsoas,
                n_lsoas=fit.n_lsoas,
                r2=None,
                rf_r2_test=None,
                features=None,
                mean_abs_shap=None,
                top_feature=None,
                top_importance=None,
                n_features=None,
                **({"y_true": None, "y_pred": None} if section == _MODEL_SECTION else {}),
            )
            for section in (*_SHAP_SECTIONS, _MODEL_SECTION)
        }

    features = [{"name": name, "importance": float(value)} for name, value in fit.importance]
    mean_abs_shap = [
        {"feature": name, "mean_abs_shap": float(value)} for name, value in fit.importance
    ]
    stats: dict[str, Any] = {
        "n_iris": fit.n_lsoas,
        "n_lsoas": fit.n_lsoas,
        "r2": fit.r2,
        "rf_r2_test": fit.r2,
        "r2_scale": "log1p(trips_per_capita)",
        "fit_method": f"{N_FOLDS}-fold out-of-fold",
        "features": features,
        "mean_abs_shap": mean_abs_shap,
        "n_features": len(features),
    }
    pairs = prepared[["iris_code"]].assign(actual=fit.y_true, predicted=fit.y_pred)
    return _coverage_payloads(stats, pairs, random_state)


def _cluster_scatter(
    section: str,
    rows: pd.DataFrame,
    labels: dict[int, str],
    columns: tuple[str, str, str],
    x_label: str,
    y_label: str,
) -> dict:
    x, y, key = columns
    data = rows[[x, y, key, "cluster"]].rename(columns={x: "x", y: "y", key: "id"})
    return build_scatter_clusters(
        data, labels, SECTION_REGISTRY[section].title, x_label=x_label, y_label=y_label,
    )


def _route_features(routes: pd.DataFrame) -> pd.DataFrame:
    values = _numeric(routes, _ROUTE_CLUSTER)
    valid = values["length_km"].ge(0) & values["stop_count"].gt(0)
    return values.where(valid)


def _fit_route_clusters(features: pd.DataFrame) -> np.ndarray:
    n = len(features)
    if n < _MIN_CLUSTER_SIZE:
        return np.full(n, -1, dtype=int)
    values = features.to_numpy(dtype=float)
    order = np.lexsort((values[:, 1], values[:, 0]))
    sorted_labels = cluster_lsoas_hdbscan(
        np.log1p(values[order]),
        min_cluster_size=max(_MIN_CLUSTER_SIZE, int(n * _ROUTE_CLUSTER_SHARE)),
        min_samples=_ROUTE_MIN_SAMPLES,
    )
    # Number clusters by their first member in (length, stop count) order.
    cluster_order = dict.fromkeys(sorted_labels[sorted_labels != -1])
    cluster_ids = {label: idx for idx, label in enumerate(cluster_order)}
    labels = np.empty(n, dtype=int)
    labels[order] = [cluster_ids.get(label, -1) for label in sorted_labels]
    return labels


def route_clusters(routes: pd.DataFrame) -> np.ndarray:
    """Return HDBSCAN labels in input order, with -1 for noise or invalid inputs."""
    features = _route_features(routes)
    valid = features.notna().all(axis=1).to_numpy()
    labels = np.full(len(routes), -1, dtype=int)
    labels[valid] = _fit_route_clusters(features.loc[valid])
    return labels


def _route_sections(routes: pd.DataFrame) -> dict[str, SectionPayload]:
    routes = _ordered(routes, "route_id")
    features = _route_features(routes).dropna()
    rows = features.join(routes["route_id"])
    n = len(rows)
    if n < _MIN_CLUSTER_SIZE:
        return {
            section: _unclustered(
                section, f"HDBSCAN needs at least {_MIN_CLUSTER_SIZE} complete routes.",
                n_routes=n, n_clusters=None, n_noise=None,
            )
            for section in _ROUTE_SECTIONS
        }
    flag = "cross_aom_int" if "cross_aom_int" in routes else "cross_aom"
    crossing = _numeric(routes.loc[rows.index], (flag,))[flag]
    rows = rows.assign(
        cluster=_fit_route_clusters(features), cross_aom_int=crossing.where(crossing.isin([0, 1])),
    )
    clustered = rows.loc[rows["cluster"].ne(-1)]
    report_cols = [*features.columns, "cross_aom_int"]
    means = clustered.groupby("cluster")[report_cols].mean().to_dict("index")
    results = {}
    for section in _ROUTE_SECTIONS:
        # The shared summary names the authority boundary column cross_la_int.
        stats = build_ml_clusters_stats(section, rows.assign(cross_la_int=rows["cross_aom_int"]))
        if not stats:
            results[section] = _unclustered(
                section, "HDBSCAN marked all eligible routes as noise.",
                n_routes=n, n_clusters=0, n_noise=n,
            )
            continue
        stats.update(n_routes=n, n_noise=n - len(clustered), n_clustered=len(clustered))
        for cluster in stats["clusters"]:
            profile = means[cluster["id"]]
            cluster["means"] = profile
            if pd.isna(profile["cross_aom_int"]):
                profile["cross_aom_int"] = None
                cluster["description"] = (
                    f"Routes averaging {profile['length_km']:.1f} km and "
                    f"{profile['stop_count']:.0f} stops (AOM crossing unavailable)"
                )
        labels = {c["id"]: c["description"] for c in stats["clusters"]}
        chart = _cluster_scatter(
            section, clustered, labels, ("length_km", "stop_count", "route_id"),
            "Route length (km)", "Stop count",
        )
        results[section] = {"stats": stats, "chart_data": chart}
    return results


def _iris_archetype(profile: pd.Series, national: pd.Series) -> str:
    if profile["urban_rural"] < 0.5 and profile["elderly_share"] > national["elderly_share"]:
        return "Elderly Rural"
    if profile["urban_rural"] > 0.5 and profile["no_car_share"] > national["no_car_share"]:
        return "Car-Free Urban"
    service = "Higher service" if profile["sqi"] >= national["sqi"] else "Lower service"
    deprivation = "higher" if profile["fedi_score"] >= national["fedi_score"] else "lower"
    return f"{service}, {deprivation} F-EDI"


def _cluster_eligible(areas: pd.DataFrame) -> pd.DataFrame:
    return areas.loc[areas[_TARGET].ge(0)].dropna(subset=list(_IRIS_CLUSTER))


def _assign_clusters(rows: pd.DataFrame) -> pd.DataFrame:
    return rows.assign(cluster=cluster_lsoas_hdbscan(rows[list(_IRIS_CLUSTER)].to_numpy()))


def _iris_clusters(areas: pd.DataFrame) -> SectionPayload:
    rows = _cluster_eligible(areas)
    n = len(rows)
    if n < _MIN_CLUSTER_SIZE:
        return _unavailable(
            f"HDBSCAN needs at least {_MIN_CLUSTER_SIZE} complete IRIS.",
            n_iris=n, n_clusters=None, n_noise=None, clusters=[],
        )
    rows = _assign_clusters(rows)
    counts = rows["cluster"].value_counts()
    profile_cols = [*_IRIS_CLUSTER, "urban_rural"]
    national = rows[profile_cols].mean()
    profiles = rows.groupby("cluster")[profile_cols].mean()
    clusters = []
    for cluster, count in counts.items():
        profile = profiles.loc[cluster]
        label = "Noise" if cluster == -1 else f"{_iris_archetype(profile, national)} ({cluster})"
        clusters.append({
            "id": int(cluster),
            "description": label,
            "n": int(count),
            "pct": round(100 * count / n, 1),
            "means": {
                col: float(value) if pd.notna(value) else None for col, value in profile.items()
            },
        })
    stats = {
        "n_iris": n,
        "entity_type": "IRIS",
        "n_clusters": int((counts.index != -1).sum()),
        "n_noise": int(counts.get(-1, 0)),
        "clusters": clusters,
    }
    return {
        "stats": stats,
        "chart_data": _cluster_scatter(
            _IRIS_SECTION, rows, {c["id"]: c["description"] for c in clusters},
            ("fedi_score", _TARGET, "iris_code"), "F-EDI 2021", "Trips per capita",
        ),
    }


def _anomalies(areas: pd.DataFrame, random_state: int) -> SectionPayload:
    rows = areas.loc[areas[_TARGET].ge(0)].dropna(subset=list(_ANOMALY))
    n = len(rows)
    if n <= _LOF_NEIGHBORS:
        return _unavailable(
            f"Anomaly detection needs more than {_LOF_NEIGHBORS} complete IRIS.",
            n_iris=n, n_anomalies=None, n_if_only=None, n_lof_only=None, n_either=None,
            n_positive=None, n_inefficiency=None, n_policy_failure=None,
        )
    # The shared classifier expects these aliases. Its deprivation deciles come only from France.
    detected = detect_anomalies(
        rows.assign(
            imd_decile=rows["fedi_decile"], service_quality_index=rows["sqi"],
            elderly_pct=rows["elderly_share"],
        ),
        list(_ANOMALY), lof_neighbors=_LOF_NEIGHBORS, random_state=random_state,
    )
    both = detected["both_anomaly"]
    iso_only = detected["iso_anomaly"] & ~both
    lof_only = detected["lof_anomaly"] & ~both
    flagged = both | iso_only | lof_only
    chart_rows = detected.assign(
        cluster=np.select([both, iso_only, lof_only], [1, 2, 3], default=0)
    )
    labels = {0: "Neither method", 1: "Both methods", 2: "Isolation Forest only", 3: "LOF only"}
    # England's counts (misc._build_anomalies) cover every IRIS either method flags.
    types = detected["anomaly_type"].value_counts()
    return {
        "stats": {
            "n_iris": n,
            "n_anomalies": int(both.sum()),
            "n_flagged": int(both.sum()),
            "pct_anomalies": float(100 * both.mean()),
            "n_if_only": int(iso_only.sum()),
            "n_lof_only": int(lof_only.sum()),
            "n_either": int(flagged.sum()),
            "type_counts": detected.loc[both, "anomaly_type"].value_counts().to_dict(),
            "n_positive": int(types.get("positive_deprived_well_served", 0)),
            "n_inefficiency": int(types.get("inefficiency_affluent_poor_served", 0)),
            "n_policy_failure": int(types.get("policy_failure_elderly_no_service", 0)),
        },
        "chart_data": _cluster_scatter(
            _ANOMALY_SECTION, chart_rows, labels, ("fedi_score", "sqi", "iris_code"),
            "F-EDI 2021", "Service Quality Index",
        ),
    }


def _empty(columns: dict[str, str]) -> pd.DataFrame:
    return pd.DataFrame({name: pd.Series(dtype=kind) for name, kind in columns.items()})


def _cluster_artifacts(areas: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """Scaler, centroids in scaled space and row labels of the d6 IRIS clustering."""
    transform = _empty({"feature": "str", "position": "int64", "mean": "float64",
                        "scale": "float64"})
    centroids = _empty({"cluster": "int64", "feature": "str", "value": "float64"})
    assignment = _empty({"iris_code": "str", "cluster": "int64"})
    rows = _cluster_eligible(prepare_iris_features(areas))
    if len(rows) >= _MIN_CLUSTER_SIZE:
        rows = _assign_clusters(rows)
        columns = list(_IRIS_CLUSTER)
        # The same fit that cluster_lsoas_hdbscan applies before HDBSCAN.
        scaler = StandardScaler()
        scaled = pd.DataFrame(
            scaler.fit_transform(rows[columns].to_numpy()), columns=columns, index=rows.index,
        )
        transform = pd.DataFrame({
            "feature": columns,
            "position": np.arange(len(columns)),
            "mean": scaler.mean_,
            "scale": scaler.scale_,
        })
        centroids = (
            scaled.loc[rows["cluster"].ne(-1)]
            .groupby(rows["cluster"])
            .mean()
            .rename_axis(index="cluster", columns="feature")
            .stack()
            .rename("value")
            .reset_index()
        )
        assignment = rows[["iris_code", "cluster"]].reset_index(drop=True)
    return {
        "ml_iris_cluster_transform": transform,
        "ml_iris_cluster_centroids": centroids,
        "ml_iris_cluster_assignment": assignment,
    }


def _shap_artifact(areas: pd.DataFrame, random_state: int) -> pd.DataFrame:
    """Signed SHAP per IRIS from the folds behind the national out-of-fold coverage fit.

    All values are on the fitted log1p(trips_per_capita) scale. A predictor that
    the fit does not use has a null column.
    """
    shap_columns = [f"shap_{name}" for name in _IRIS_MODEL]
    fit, complete = _fit_iris_coverage(areas, random_state=random_state)
    if fit.reason is not None:
        return _empty({
            "iris_code": "str", "fold": "int64",
            **dict.fromkeys(("baseline_log1p", "prediction_log1p", *shap_columns), "float64"),
        })
    import shap

    features = [name for name in _IRIS_MODEL if complete[name].notna().any()]
    X = pd.DataFrame(complete[features].to_numpy(float), columns=features)
    y_log = np.log1p(complete[_TARGET].to_numpy(float))
    fold_ids = np.empty(len(X), dtype=int)
    baseline = np.empty(len(X))
    predicted = np.empty(len(X))
    signed = np.empty((len(X), len(features)))
    # Repeats the folds of coverage_model._fit, which keeps only mean absolute SHAP.
    folds = KFold(n_splits=N_FOLDS, shuffle=True, random_state=random_state)
    for fold, (train, test) in enumerate(folds.split(X)):
        forest = RandomForestRegressor(
            n_estimators=200, max_depth=10, min_samples_leaf=MIN_LEAF,
            n_jobs=fit_jobs(), random_state=random_state,
        )
        forest.fit(X.iloc[train], y_log[train])
        forest.set_params(n_jobs=1)
        explainer = shap.TreeExplainer(forest)
        fold_ids[test] = fold
        predicted[test] = forest.predict(X.iloc[test])
        signed[test] = explainer.shap_values(X.iloc[test])
        baseline[test] = np.ravel(explainer.expected_value)[0]
    if not np.array_equal(np.expm1(predicted), np.asarray(fit.y_pred)):
        raise ValueError("SHAP folds do not reproduce the published coverage predictions")
    values = pd.DataFrame(signed, columns=[f"shap_{name}" for name in features])
    return pd.DataFrame({
        "iris_code": complete["iris_code"].to_numpy(),
        "fold": fold_ids,
        "baseline_log1p": baseline,
        "prediction_log1p": predicted,
    }).join(values.reindex(columns=shap_columns))


def build_ml_artifacts(areas: pd.DataFrame, *, random_state: int = 42) -> dict[str, pd.DataFrame]:
    """Return the national tables that let a verifier recompute the France ML checks.

    Pass the unfiltered IRIS rows of one mode. Section payloads are not touched.
    """
    with parallel_config(backend="threading"):
        shap_rows = _shap_artifact(areas, random_state)
    return {**_cluster_artifacts(areas), "ml_iris_shap": shap_rows}


def build_section_results(
    iris: pd.DataFrame,
    routes: pd.DataFrame,
    *,
    reach: pd.DataFrame | None = None,
    random_state: int = 42,
) -> dict[str, SectionPayload]:
    """Return national France stats and chart_data, once per mode, for FR-6 wiring."""
    areas = prepare_iris_features(iris, reach)
    return {
        **_model_sections(areas, random_state),
        **_route_sections(routes),
        _IRIS_SECTION: _iris_clusters(areas),
        _ANOMALY_SECTION: _anomalies(areas, random_state),
    }
