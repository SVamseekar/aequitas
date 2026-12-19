"""Metric declarations for national and scoped section verification."""

from dataclasses import dataclass
from itertools import product
from math import isfinite
from typing import Literal

from aequitas.verify.france import metric_modules

Number = int | float | None
Value = Number | dict[str, Number]
CompareKind = Literal["scalar", "number", "list", "set", "matrix", "map", "rank"]

FRANCE_MODES = ("bus", "all")
FRANCE_REGIONS = (
    "auvergne-rhone-alpes",
    "bourgogne-franche-comte",
    "bretagne",
    "centre-val-de-loire",
    "corse",
    "grand-est",
    "hauts-de-france",
    "ile-de-france",
    "normandie",
    "nouvelle-aquitaine",
    "occitanie",
    "pays-de-la-loire",
    "provence-alpes-cote-dazur",
)


@dataclass(frozen=True)
class Scope:
    mode: str
    region: str
    urban_rural: str


FRANCE_SCOPES = tuple(
    Scope(*parts)
    for parts in product(FRANCE_MODES, ("all", *FRANCE_REGIONS), ("all", "urban", "rural"))
)


@dataclass(frozen=True)
class SectionMetric:
    """Compare a JSON field within the published and independently computed stats.

    `second` selects one column containing a JSON stats object for the scope.
    The query can use DuckDB variables verify_mode, verify_region and
    verify_urban_rural. Rank tolerance is the minimum Spearman correlation.
    """

    section_id: str
    json_path: str
    second: str
    tolerance: float = 0.0
    compare: CompareKind = "scalar"
    scopes: tuple[Scope, ...] = FRANCE_SCOPES
    optional: bool = False

    def __post_init__(self) -> None:
        if not self.scopes or set(self.scopes) - set(FRANCE_SCOPES):
            raise ValueError(f"invalid scopes for section metric {self.key}")
        if self.compare == "rank":
            valid_tolerance = -1 <= self.tolerance <= 1
        else:
            valid_tolerance = isfinite(self.tolerance) and self.tolerance >= 0
        if not valid_tolerance:
            raise ValueError(f"invalid tolerance for section metric {self.key}")

    @property
    def key(self) -> str:
        return f"{self.section_id}:{self.json_path}"


def section_metrics(country: str) -> tuple[SectionMetric, ...]:
    if country != "france":
        return ()
    metrics: dict[str, SectionMetric] = {}
    for module in metric_modules():
        for metric in module.SECTION_METRICS:
            if metric.key in metrics:
                raise ValueError(f"duplicate section metric {metric.key}")
            metrics[metric.key] = metric
    return tuple(metrics.values())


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
