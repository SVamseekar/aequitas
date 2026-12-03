"""Scalar and area-keyed metric declarations for national verification."""

from dataclasses import dataclass
from typing import Literal

Number = int | float | None
Value = Number | dict[str, Number]


@dataclass(frozen=True)
class Metric:
    warehouse_query: str
    second_query: str
    tolerance: float = 0.0
    grain: Literal["national", "area"] = "national"
    summary: Literal["mean", "sum"] = "mean"


METRICS = {
    "area_count": Metric(
        "SELECT count(*) FROM warehouse_areas",
        "SELECT area_count FROM second_national",
    ),
    "total_population": Metric(
        "SELECT sum(population) FROM warehouse_areas",
        "SELECT total_population FROM second_national",
        0.01,
    ),
    "population_within_400m": Metric(
        "SELECT sum(CASE WHEN covered THEN population WHEN NOT covered THEN 0 END) "
        "FROM warehouse_areas",
        "SELECT population_within_400m FROM second_national",
        0.01,
    ),
    "weekday_trips_per_area": Metric(
        "SELECT area_id, weekday FROM warehouse_areas",
        "SELECT area_id, weekday FROM second_areas",
        grain="area",
    ),
    "evening_trips": Metric(
        "SELECT area_id, evening FROM warehouse_areas",
        "SELECT area_id, evening FROM second_areas",
        grain="area",
        summary="sum",
    ),
    "deprivation_service_r": Metric(
        "SELECT r FROM warehouse_published",
        "SELECT deprivation_service_r FROM second_national",
        0.00005,
    ),
    "composite_score": Metric(
        "SELECT score FROM warehouse_published",
        "SELECT value FROM second_score",
        0.05,
    ),
    "gini": Metric(
        "SELECT gini FROM warehouse_published",
        "SELECT gini FROM second_equity",
        0.00005,
    ),
    "palma": Metric(
        "SELECT palma FROM warehouse_published",
        "SELECT palma FROM second_equity",
        0.0005,
    ),
    "concentration_index": Metric(
        "SELECT concentration_index FROM warehouse_published",
        "SELECT concentration_index FROM second_equity",
        0.00005,
    ),
}
