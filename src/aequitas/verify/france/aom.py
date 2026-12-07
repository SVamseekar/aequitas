"""Independent arithmetic and published comparisons for the France AOM worksheets."""

import json
from hashlib import sha256
from pathlib import Path
from statistics import mean, median
from typing import TYPE_CHECKING

import duckdb
import pandas as pd
import pyarrow.parquet as pq

from aequitas.verify.compare import Check, close
from aequitas.verify.france.policy import (
    _dgitm_vot,
    _igedd_vot,
    _parameters,
    _quinet_2025_price,
    _rebase,
    governance_tier,
    readiness,
)

if TYPE_CHECKING:
    from aequitas.verify.samples import CoveredInputs, ReadinessInputs

PARAMETERS = Path("src/aequitas/analytics/appraisal_parameters/france.yaml")
SCHEME_METADATA = b"aequitas_france_schemes"
TCU_TIERS = {
    "200054807": "a_plus", "241200187": "b", "253100986": "a_plus", "287500078": "idf",
}
COMMERCIAL_OUTTURN_YEAR = {"200054807": 2024, "253100986": 2025}
IDFM_AOM_ID = "287500078"
IDFM_PS1_REGION = "ile-de-france"
IDFM_PS1_TARGET_MIN = 60
AOM_SECTION_FIELDS = {
    "ps1": {
        "time_benefit_eur": "annual_time_benefit_eur",
        "covered_time_benefit_eur": "covered_annual_time_benefit_eur",
    },
    "j2": {
        "pv_benefits_eur": "pv_benefits",
        "pv_costs_eur": "pv_costs",
        "bcr": "bcr",
    },
    "j3": {
        "co2_saving_tonnes": "net_tonnes_saved",
        "co2_value_eur": "annual_carbon_benefit_eur",
    },
}


def worksheet_readiness(
    raw: "ReadinessInputs", population: float | None, vm_taux: float | None,
) -> dict[str, float | None]:
    """Combine the worksheet's Cerema rate counts and covered INSEE population."""
    tier = governance_tier(raw.legal_form, raw.name)
    if (
        population is None or raw.covered_population > population
        or raw.vm_below + raw.vm_tied > raw.vm_count
    ):
        raise ValueError("Invalid AOM readiness source tallies")
    points = None if tier is None else 100 * (4 - tier) / 3
    percentile = (
        100 * (raw.vm_below + (raw.vm_tied + 1) / 2) / raw.vm_count
        if vm_taux is not None and raw.vm_count >= 2 and raw.vm_tied else None
    )
    coverage = 100 * raw.covered_population / population if population > 0 else None
    parts = [part for part in (points, percentile, coverage) if part is not None]
    return {
        "governance_tier": tier,
        "tier_points": points,
        "vm_percentile": percentile,
        "coverage_pct": coverage,
        "franchising_readiness": mean(parts) if len(parts) >= 2 else None,
    }


def parameter_values(profile: dict, year: int, is_idf: bool) -> dict[str, float | None]:
    """Opening-year VoT, standard-bus operating bounds and carbon valuation."""
    price_year = profile["price_year"]
    scheme = {"price_year": price_year, "ile_de_france": is_idf}
    base = profile["bases"]["opex_bounds"]
    low, high = (
        _rebase(rate * (1 + profile["opex_growth"]) ** (year - base),
                base, price_year, profile["indices"])
        for rate in profile["opex_bounds"]
    )
    return {
        "vot_dgitm_eur_per_h": _dgitm_vot(scheme, {}, year, profile),
        "vot_igedd_eur_per_h": _igedd_vot(scheme, {}, year, profile),
        "opex_low_eur_per_vkm": low,
        "opex_high_eur_per_vkm": high,
        "carbon_price_eur_per_t": _quinet_2025_price(year, price_year, profile),
    }


def _frequency_penalty(interval: float, profile: dict) -> float:
    band = profile["scheduled_frequency_effect"]
    short, long = band["high_frequency_max_min"], band["low_frequency_min_min"]
    half_wait = profile["wait_weight"] / 2
    low_rate = band["low_frequency_interval_share"]
    allowance = band["low_frequency_allowance_min"]
    if interval <= short:
        return interval * half_wait
    if interval >= long:
        return allowance + interval * low_rate
    return short * half_wait + (interval - short) / (long - short) * (
        allowance + long * low_rate - short * half_wait
    )


def covered_benefit(
    boardings: float, covered_headway: float, headway_before: float, target: float,
    vot: float, profile: dict,
) -> float:
    """IGEDD schedule penalty with the rule of half and first-year demand response."""
    if headway_before <= target:
        raise ValueError("The covered frequency cohort must be below the service target")
    ratio = headway_before / target
    extra = boardings * (ratio - 1) * profile["elasticity"]["1"]["central"]
    minutes = _frequency_penalty(covered_headway, profile) - _frequency_penalty(
        covered_headway / ratio, profile,
    )
    return (boardings + extra / 2) * minutes / 60 * vot


def _service_digest(bus: pd.DataFrame) -> str:
    """Read the retained scheme receipt's canonical bus-input fingerprint."""
    text = ["com", "region", "urban_rural", "aom_id", "aom_name", "is_idfm"]
    numeric = [
        "lat", "lon", "population", "weekday_trips", "trips_per_capita",
        "density_level", "elderly_share", "fedi_decile",
    ]
    rows = bus.set_index("iris_code", verify_integrity=True).sort_index()
    labels = rows.reindex(columns=text).astype("string")
    numbers = rows.reindex(columns=numeric).astype("float64")
    csv = pd.concat([labels, numbers], axis=1).to_csv(float_format="%.17g", lineterminator="\n")
    return sha256(csv.encode()).hexdigest()


def _section(
    db: duckdb.DuckDBPyConnection, path: Path, section_id: str, price_year: int,
    region: str = "all",
) -> dict:
    rows = db.execute("""
        SELECT stats_json FROM read_parquet(?)
        WHERE mode = 'bus' AND record_type = 'section' AND section_id = ?
          AND region = ? AND urban_rural = 'all' AND aom_id IS NULL AND price_year = ?
    """, [str(path), section_id, region, price_year]).fetchall()
    if len(rows) > 1:
        raise ValueError(f"Multiple retained bus {section_id} sections for {region}")
    return json.loads(rows[0][0]) if rows else {}


def _aom_scheme_results(
    db: duckdb.DuckDBPyConnection, path: Path, aom_id: str, price_year: int,
) -> dict:
    """An absent field stays absent. Only an explicitly scoped published null can match."""
    rows = db.execute("""
        SELECT section_id, stats_json FROM read_parquet(?)
        WHERE mode = 'bus' AND record_type = 'section' AND aom_id = ?
          AND region = 'all' AND urban_rural = 'all' AND price_year = ?
          AND section_id IN ('ps1', 'j2', 'j3')
    """, [str(path), aom_id, price_year]).fetchall()
    if len({section for section, _ in rows}) != len(rows):
        raise ValueError(f"Multiple retained appraisal sections for {aom_id}")
    actual = {}
    for section, data in rows:
        stats = json.loads(data)
        actual.update({
            key: stats[field] for key, field in AOM_SECTION_FIELDS[section].items()
            if field in stats
        })
    return actual


def _idfm_regional_ps1_results(
    db: duckdb.DuckDBPyConnection, path: Path, bus: pd.DataFrame, price_year: int,
) -> dict:
    """Use the regional bus PS1 row when it matches the reviewed IDFM screen."""
    regional = _section(db, path, "ps1", price_year, IDFM_PS1_REGION)
    if regional.get("headway_after_min") != IDFM_PS1_TARGET_MIN:
        return {}

    eligible = bus.loc[bus["fedi_decile"].eq(1)]
    idfm_iris = set(eligible.loc[eligible["aom_id"].eq(IDFM_AOM_ID), "iris_code"])
    regional_iris = set(eligible.loc[eligible["region"].eq(IDFM_PS1_REGION), "iris_code"])
    if (
        not idfm_iris or idfm_iris != regional_iris
        or len(regional_iris) != regional.get("scoped_iris")
    ):
        return {}

    # PS1 publishes both time and carbon fields for this cohort. J2 needs AOM funding.
    fields = AOM_SECTION_FIELDS["ps1"] | AOM_SECTION_FIELDS["j3"]
    return {key: regional[field] for key, field in fields.items() if field in regional}


def _validation(db: duckdb.DuckDBPyConnection, path: Path, aom_id: str) -> dict:
    rows = db.execute("""
        SELECT year, scope, scheduled_km, boardings, vehicle_km,
               calibration_factor, boardings_per_vehicle_km
        FROM read_parquet(?)
        WHERE mode = 'bus' AND record_type = 'aom_validation' AND aom_id = ?
    """, [str(path), aom_id]).fetchall()
    actual = {}
    for year, scope, km, boardings, vehicle_km, factor, rate in rows:
        if scope == "urban_regular_bus_commercial" and year == COMMERCIAL_OUTTURN_YEAR.get(aom_id):
            if "outturn_voyages" in actual:
                raise ValueError(f"Multiple retained commercial bus outturns for {aom_id}")
            actual.update(
                scheduled_bus_km_2027=km, outturn_voyages=boardings,
                outturn_veh_km=vehicle_km, calibration_factor=factor, boardings_per_veh_km=rate,
            )
        elif aom_id == "241200187" and year == 2016 and (
            scope == "historical_operator_network_including_deadhead"
        ):
            actual.update(tcu_2016_voyages=boardings, tcu_2016_veh_km=vehicle_km)
    return actual


def _aom_rows(db: duckdb.DuckDBPyConnection, aom_id: str) -> dict:
    cursor = db.execute("""
        SELECT sum(population) AS rp2023_population, count(*) AS n_iris,
               count(*) FILTER (WHERE within_400m) AS covered_iris,
               sum(weekday_trips) AS weekday_trips, sum(evening_trips) AS evening_trips
        FROM iris_service_by_mode WHERE mode = 'bus' AND aom_id = ?
        GROUP BY aom_id
    """, [aom_id])
    row = cursor.fetchone()
    return dict(zip((column[0] for column in cursor.description), row, strict=True)) if row else {}


def _check(
    aom_id: str, field: str, observed: float | None, expected: float | None, tolerance: float,
) -> Check:
    return Check(
        "c", f"aom/{aom_id}:{field}",
        "PASS" if close(observed, expected, tolerance) else "FAIL",
        observed, expected, tolerance,
    )


def _published_readiness_check(
    db: duckdb.DuckDBPyConnection, aom_id: str, name: str, score: float | None,
) -> list[Check]:
    if not db.sql("""
        SELECT count(*) FROM information_schema.tables WHERE table_name = 'section_results'
    """).fetchone()[0]:
        return []
    # BSA3 publishes a score at the AOM level only for its named top AOM.
    row = db.execute("""
        SELECT (stats->>'top_score')::DOUBLE
        FROM section_results
        WHERE mode = 'bus' AND region = 'all' AND urban_rural = 'all'
          AND section_id = 'bsa3_tier_distribution' AND (stats->>'top_lad') = ?
          AND json_exists(stats, '$.top_score')
    """, [name]).fetchone()
    if row is None:
        return []
    return [_check(aom_id, "published_franchising_readiness", row[0], score, 1e-6)]


def _covered_checks(
    db: duckdb.DuckDBPyConnection,
    path: Path,
    aom_id: str,
    raw: "CoveredInputs",
    full_headway: float,
    boardings: float,
    regional_benefit: float,
    price_year: int,
    tolerance: float,
) -> list[Check]:
    """Compare only the equivalent regional benefit and the retained AOM primitives."""
    row = db.execute("""
        SELECT max(headway_min),
               sum(scheduled_km) FILTER (WHERE aom_id = ? AND run_share > 0),
               sum(baseline_boardings) FILTER (WHERE aom_id = ? AND run_share > 0)
        FROM read_parquet(?) WHERE mode = 'bus' AND record_type = 'iris_mileage' AND iris_code = ?
    """, [aom_id, aom_id, str(path), raw.iris_code]).fetchone()
    headway, scheduled_km, retained_boardings = row
    checks = [
        _check(aom_id, "cohort_headway_min", headway, full_headway, 1e-6),
        _check(aom_id, "covered_scheduled_km", scheduled_km, raw.covered_scheduled_km, 0.01),
        _check(aom_id, "covered_baseline_boardings", retained_boardings, boardings, 0.01),
    ]
    regional = _section(db, path, "ps1", price_year, raw.region)
    metric = f"aom/{aom_id}:regional_covered_time_benefit_eur"
    if "covered_annual_time_benefit_eur" not in regional:
        return checks + [
            Check("c", metric, "UNVERIFIED", detail="No retained regional PS1 result."),
        ]

    # Presence of a published regional total is insufficient. Its positive-mileage,
    # calibrated cohort must be this IRIS alone, with matching scale and target.
    contributors = db.execute("""
        WITH mileage AS (
            SELECT iris_code, max(headway_min) AS headway, sum(scheduled_km) AS km,
                   count(baseline_boardings) FILTER (WHERE run_share > 0) AS calibrated
            FROM read_parquet(?) WHERE mode = 'bus' AND record_type = 'iris_mileage'
            GROUP BY iris_code
        )
        SELECT m.iris_code FROM mileage m JOIN iris_service_by_mode s USING (iris_code)
        WHERE s.mode = 'bus' AND s.region = ? AND s.fedi_decile = 1
          AND m.headway > ? AND m.km > 0 AND m.calibrated > 0
    """, [str(path), raw.region, raw.peer_headway_min]).fetchall()
    if contributors != [(raw.iris_code,)]:
        return checks + [Check(
            "c", metric, "UNVERIFIED",
            detail="The regional PS1 covered cohort differs from the audited IRIS.",
        )]
    return checks + [
        _check(aom_id, "regional_cohort_headway_min", regional.get("headway_before_min"),
               raw.regional_cohort_headway_min, 1e-6),
        _check(aom_id, "peer_headway_min", regional.get("headway_after_min"),
               raw.peer_headway_min, 1e-6),
        _check(aom_id, "regional_covered_time_benefit_eur",
               regional["covered_annual_time_benefit_eur"], regional_benefit, tolerance),
    ]


def aom_values(
    db: duckdb.DuckDBPyConnection,
    root: Path,
    aom_id: str,
    weekday: str,
    inputs: dict,
    covered: "CoveredInputs | None",
    money_tolerance: float,
) -> tuple[dict[str, object], list[Check]]:
    if not db.execute("""
        SELECT count(*) FROM information_schema.tables WHERE table_name = 'aom_governance'
    """).fetchone()[0]:
        return {}, []
    register = db.sql("SELECT * FROM aom_governance").df()
    bus = db.sql("SELECT * FROM iris_service_by_mode WHERE mode = 'bus'").df()
    register["governance_tier"] = [
        governance_tier(form, name)
        for form, name in zip(register["forme_juridique"], register["aom_name"], strict=True)
    ]
    scored = readiness(register, bus.rename(columns={"within_400m": "covered"}))
    selected = scored.loc[scored["aom_id"].eq(aom_id)]
    if len(selected) != 1:
        raise ValueError(f"expected one published AOM row for {aom_id}, found {len(selected)}")
    row = selected.iloc[0]
    actual = {
        key: None if pd.isna(row[column]) else float(row[column])
        for key, column in {
            "governance_tier": "governance_tier", "tier_points": "tier_points",
            "vm_taux": "vm_taux", "vm_percentile": "vm_percentile",
            "coverage_pct": "coverage_pct", "franchising_readiness": "score",
        }.items()
    }
    actual.update(_aom_rows(db, aom_id))
    checks = _published_readiness_check(
        db, aom_id, row["aom_name"], actual["franchising_readiness"],
    )

    path = root / "data/processed/france/schemes.parquet"
    if not path.is_file():
        return actual, checks
    metadata = pq.read_metadata(path).metadata or {}
    receipt = json.loads(metadata.get(SCHEME_METADATA, b"{}"))
    pins = receipt.get("service_sha256_by_mode", {"bus": receipt.get("bus_service_sha256")})
    if receipt.get("reference_date") != weekday or pins.get("bus") != _service_digest(bus):
        raise ValueError("Retained AOM scheme inputs do not match the warehouse bus snapshot")
    years = db.execute("""
        SELECT DISTINCT opening_year FROM read_parquet(?) WHERE mode = 'bus'
    """, [str(path)]).fetchall()
    if len(years) != 1 or years[0][0] is None:
        raise ValueError("Expected one opening year for the retained bus scheme")
    year = years[0][0]
    profile = _parameters(root / PARAMETERS)
    values = parameter_values(profile, year, row["region_code"] == "11")
    actual.update(values)
    actual.update(_validation(db, path, aom_id))
    published = _aom_scheme_results(db, path, aom_id, profile["price_year"])
    if aom_id == IDFM_AOM_ID:
        actual.update(_idfm_regional_ps1_results(db, path, bus, profile["price_year"]))
    actual.update(published)

    carbon = _section(db, path, "j3", profile["price_year"])
    q19 = carbon.get("quinet_2019_sensitivity", {})
    if (
        "carbon_price" in q19 and q19.get("carbon_valuation_year") == year
        and q19.get("price_year") == profile["price_year"]
    ):
        actual["quinet_2019_carbon_eur_per_t"] = q19["carbon_price"]
    if "carbon_price" in carbon and carbon.get("diversion_valuation_year") == year:
        checks.append(_check(
            aom_id, "published_carbon_price_eur_per_t", carbon["carbon_price"],
            values["carbon_price_eur_per_t"], 1e-6,
        ))

    tier = TCU_TIERS.get(aom_id)
    a7 = _section(db, path, "a7", profile["price_year"])
    benchmarks = [
        item["eur_per_vehicle_km_by_tier"]
        for item in a7.get("tcu_cost_benchmarks", [])
        if item["source"]["price_base"] == 2022 and item["price_year"] == profile["price_year"]
    ]
    if len(benchmarks) > 1:
        raise ValueError("Multiple retained 2022 TCU operating-cost benchmarks")
    if benchmarks and tier in benchmarks[0]:
        actual["tcu_opex_2022_eur_per_vkm"] = benchmarks[0][tier]

    if covered is not None:
        # Outturn boardings/commercial km and the matched operator's scheduled km
        # are transcribed from the cited report and GTFS. The commercial-km terms
        # in the calibration factor and boardings per commercial km cancel.
        boardings = (
            inputs["outturn_voyages"] * covered.covered_scheduled_km
            / inputs["scheduled_bus_km_2027"]
        )
        vot = values["vot_dgitm_eur_per_h"]
        if vot is not None:
            covered_headway = median(
                seconds / (60 * intervals) for seconds, intervals in covered.covered_gaps
            )
            full_headway = median(
                seconds / (60 * intervals)
                for seconds, intervals in covered.covered_gaps + covered.other_gaps
            )
            independent = covered_benefit(
                boardings, covered_headway, full_headway,
                covered.peer_headway_min, vot, profile,
            )
            if "covered_time_benefit_eur" in published:
                checks.append(_check(
                    aom_id, "published_covered_time_benefit_eur",
                    published["covered_time_benefit_eur"], independent, money_tolerance,
                ))
            actual.setdefault("covered_time_benefit_eur", independent)
            regional = covered_benefit(
                boardings, covered_headway, covered.regional_cohort_headway_min,
                covered.peer_headway_min, vot, profile,
            )
            checks.extend(_covered_checks(
                db, path, aom_id, covered, full_headway, boardings, regional,
                profile["price_year"], money_tolerance,
            ))
    return actual, checks
