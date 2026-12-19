"""Metrics router — GET /api/metrics/ticker."""
from __future__ import annotations

import json
import math

import duckdb
from fastapi import APIRouter, Depends
from loguru import logger

from aequitas.analytics.equity import DEPRIVATION_RANK_ORDER, PALMA_FORMULA
from aequitas.api.deps import country_warehouse

router = APIRouter(tags=["metrics"])

@router.get("/metrics/ticker")
def get_ticker_metrics(
    region: str = "all",
    urban_rural: str = "all",
    country: str = "england",
    mode: str = "bus",
    db: duckdb.DuckDBPyConnection | None = Depends(country_warehouse),
) -> list[dict[str, str | None]]:
    """Return headline stats for the metrics ticker for the active filters."""
    if db is None:
        return _build_live_ticker({})

    try:
        cols = [r[1] for r in db.execute("PRAGMA table_info('section_results')").fetchall()]
        sql = """
            SELECT section_id, stats
            FROM section_results
            WHERE region = ? AND urban_rural = ?
              AND section_id IN ('f1_gini', 'b2_operating_hours', 'b3_weekend_penalty', 'b1_frequency')
        """
        params: list = [region, urban_rural]
        if "mode" in cols:
            m = (mode or "bus").strip().lower()
            if m not in {"bus", "all"}:
                m = "bus"
            sql += " AND mode = ?"
            params.append(m)
        rows = db.execute(sql, params).fetchall()
    except duckdb.CatalogException:
        logger.warning("section_results table not found")
        return _build_live_ticker({})

    if not rows:
        return _build_live_ticker({})

    stats_by_section = {
        section_id: json.loads(stats) if isinstance(stats, str) else (stats or {})
        for section_id, stats in rows
    }
    entity = {
        "ireland": "Small Areas",
        "netherlands": "buurten",
        "france": "IRIS",
    }.get(country, "LSOAs")
    metrics = _build_live_ticker(
        stats_by_section,
        england_national=country == "england" and region == urban_rural == "all",
        entity=entity,
    )
    try:
        from aequitas.api.services.score import score_for_filter

        scored = score_for_filter(
            db, region, urban_rural, mode=mode if country in {"netherlands", "france"} else None
        )
        if scored.score is None:
            score_chip = {
                "key": "in_country_score",
                "label": "In-country score",
                "value": None,
                "sub": scored.note or "no score for this filter",
            }
        else:
            score_chip = {
                "key": "in_country_score",
                "label": "In-country score",
                "value": (
                    f"{scored.score:.1f}"
                    if abs(scored.score - round(scored.score)) > 0.05
                    else f"{scored.score:.0f}"
                ),
                "sub": scored.note or "0–100, this filter",
            }
        dated = _network_date_chip(country)
        return [score_chip, *([dated] if dated else []), *metrics]
    except Exception:
        dated = _network_date_chip(country)
        return [*([dated] if dated else []), *metrics]


def _network_date_chip(country: str) -> dict | None:
    """Live pack shows the harvest / as_of date. Unknown pack= never reaches here."""
    try:
        from aequitas.warehouse.packs import current_pack

        rec = current_pack(country) or {}
        as_of = rec.get("as_of") or rec.get("pack_id")
        if not as_of:
            return None
        label = {
            "england": "BODS pack",
            "ireland": "TFI pack",
            "netherlands": "OVapi pack",
            "france": "NAP harvest",
        }.get(country, "Network")
        return {
            "key": "network_date",
            "label": label,
            "value": str(as_of),
            "sub": "network date",
        }
    except Exception:
        return None


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else None


def _filter_sqi(stats_by_section: dict[str, dict], *, england_national: bool) -> float | None:
    """Read SQI using observations from the requested filter."""
    freq = stats_by_section.get("b1_frequency") or {}
    if freq.get("insufficient_data"):
        return None
    if england_national:
        return _number(freq.get("national_avg", freq.get("value")))
    # Some historical empty cuts still carry a regional or national SQI.
    has_areas = bool(stats_by_section.get("f1_gini")) or (
        (stats_by_section.get("b2_operating_hours") or {}).get("n_evening_isolated") is not None
    )
    return _number(freq.get("value")) if has_areas else None


def _build_live_ticker(
    stats_by_section: dict[str, dict],
    *,
    england_national: bool = False,
    entity: str = "LSOAs",
) -> list[dict[str, str | None]]:
    """Format the six headline observations from the active section rows."""
    equity = stats_by_section.get("f1_gini") or {}
    gini = _number(equity.get("gini"))
    current_order = equity.get("deprivation_rank_order") == DEPRIVATION_RANK_ORDER
    palma = _number(equity.get("palma")) if current_order else None
    ci = _number(equity.get("concentration_index")) if current_order else None
    ci_note = "negative indicates concentration among more deprived people"
    if ci is not None:
        if ci < 0:
            ci_note = "concentrated among more deprived people"
        elif ci > 0:
            ci_note = "concentrated among less deprived people"
        else:
            ci_note = "no net concentration by deprivation rank"

    metrics = [
        {"key": "gini", "label": "Gini Coefficient", "value": f"{gini:.4f}" if gini is not None else None,
         "sub": "bus service inequality"},
        {"key": "palma", "label": "Palma Ratio", "value": f"{palma:.3f}×" if palma is not None else None,
         "sub": PALMA_FORMULA},
        {"key": "concentration_index", "label": "Concentration Index", "value": f"{ci:+.4f}" if ci is not None else None,
         "sub": ci_note},
    ]

    for section_id, suffix, key, label in (
        ("b2_operating_hours", "evening_isolated", "evening_isolated", "Evening Isolated"),
        ("b3_weekend_penalty", "sunday_desert", "sunday_deserts", "Sunday Deserts"),
    ):
        stats = stats_by_section.get(section_id) or {}
        if stats.get("insufficient_data"):
            stats = {}
        count = _number(stats.get(f"n_{suffix}"))
        pct = _number(stats.get(f"pct_{suffix}"))
        metrics.append({
            "key": key, "label": label, "value": f"{pct:.1f}%" if pct is not None else None,
            "sub": f"{count:,.0f} {entity}" if count is not None else "no count for this filter",
        })

    sqi = _filter_sqi(stats_by_section, england_national=england_national)
    metrics.append({
        "key": "mean_sqi", "label": "Mean SQI", "value": f"{sqi:.1f}" if sqi is not None else None,
        "sub": "out of 100",
    })
    return metrics
