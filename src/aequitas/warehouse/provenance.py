"""Provenance tracking — trace every warehouse metric to source data.

Every metric stored in section_results must have a ProvenanceEntry that records:
- The formula used to compute it
- The input values
- The source Parquet files

This ensures every figure on screen can be traced back to source data.
"""

from dataclasses import dataclass, field

from aequitas.analytics.equity import CI_FORMULA, DEPRIVATION_RANK_ORDER, PALMA_FORMULA


@dataclass
class ProvenanceEntry:
    """Records how a warehouse metric was derived.

    Attributes:
        metric_id: Unique identifier (e.g. "gini_coefficient").
        value: The computed metric value.
        formula: Human-readable formula string.
        inputs: Dict of input variable names to their values.
        source_files: List of Parquet/CSV files used as inputs.
    """

    metric_id: str
    value: float | None
    formula: str
    inputs: dict[str, float | None] = field(default_factory=dict)
    source_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """Serialise for DuckDB JSON storage."""
        return {
            "metric_id": self.metric_id,
            "value": self.value,
            "formula": self.formula,
            "inputs": self.inputs,
            "source_files": self.source_files,
        }


def build_equity_provenance(gini: float | None, palma: float | None, ci: float | None) -> list[ProvenanceEntry]:
    """Build provenance entries for the three equity metrics.

    Args:
        gini: Gini coefficient value.
        palma: Palma ratio value.
        ci: Concentration Index value.

    Returns:
        List of three ProvenanceEntry objects.
    """
    return [
        ProvenanceEntry(
            metric_id="gini_national",
            value=gini,
            formula="1 - 2 * trapezoid(cum_service, cum_pop)",
            inputs={"gini": gini},
            source_files=["lsoa_service_quality.parquet", "master_lsoa_table.parquet"],
        ),
        ProvenanceEntry(
            metric_id="palma_ratio",
            value=palma,
            formula=PALMA_FORMULA,
            inputs={"palma": palma},
            source_files=["lsoa_service_quality.parquet", "master_lsoa_table.parquet"],
        ),
        ProvenanceEntry(
            metric_id="concentration_index",
            value=ci,
            formula=CI_FORMULA,
            inputs={"ci": ci},
            source_files=["lsoa_service_quality.parquet", "imd2025_all_ranks_scores_deciles.csv"],
        ),
    ]


# These stored narratives can contain superseded equity or appraisal claims.
EQUITY_APPRAISAL_SECTIONS = frozenset({
    "f1_gini", "a4_coverage_equity", "j1_economic_value", "j2_bcr", "ps5_scenario_comparison",
    "a7_investment_gap", "j3_carbon",
})


def has_legacy_metric_narrative(section_id: str, stats: dict, narrative: str) -> bool:
    """Identify stored claims from the former equity or BCR methods."""
    if section_id in {"f1_gini", "a4_coverage_equity"}:
        return (
            ("palma" in stats or "concentration_index" in stats)
            and stats.get("deprivation_rank_order") != DEPRIVATION_RANK_ORDER
        )
    if section_id == "j1_economic_value":
        return "annual_benefit" in stats and stats.get("appraisal_method") != "bus_scheme_v1"
    if section_id == "j2_bcr":
        return stats.get("bcr") is not None and (not stats.get("appraisal_source") or stats.get("appraisal_method") != "bus_scheme_v1")
    if section_id == "ps5_scenario_comparison":
        return "best_bcr_scenario" in stats
    if section_id == "a7_investment_gap":
        return "strongest BCR" in narrative
    if section_id == "j3_carbon":
        return "included in BCR calculations" in narrative
    return False
