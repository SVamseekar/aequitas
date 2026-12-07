"""France null reasons: generic reasons prove, production-specific claims stay pending."""

from pathlib import Path

import duckdb
import pytest

from aequitas.verify import compare
from aequitas.verify.compare import null_reason_status, register_proof_set
from aequitas.verify.france import null_reasons as nr
from aequitas.verify.france import policy
from aequitas.verify.registry import Scope, SectionMetric

P = {
    "opex_mode_bounds": {"bus": [2, 6], "bhns": [4.5, 6], "tram": [6.5, 9.5], "metro": [7, 14]},
}
AOM = "AOM 200000628 (2016, historical_operator_network_including_deadhead)"
REGISTER = (
    "aom,year,voyages,veh_km,source_file,page,scope,method\n"
    "200000628,2015,1,1,a.csv,p,urban_regular_bus_commercial,m\n"
    "200000628,2016,1,1,a.csv,p,historical_operator_network_including_deadhead,m\n"
    "200003325,2016,1,1,,p,historical_bus_km_including_deadhead,m\n"
    "241200187,2023,1,1,b.pdf,p,urban_regular_bus_commercial,m\n"
)


def _aom(tmp_path: Path, text: str = REGISTER) -> tuple[str, ...]:
    path = tmp_path / "aom_outturn.csv"
    path.write_text(text, encoding="utf-8")
    return (register_proof_set(nr.AOM_SCOPE_SET, nr.aom_scope_sentences(path)),)


def _status(
    reason: str, field: str, scenario: str = "ps1", mode: str = "bus",
    aom: tuple[str, ...] = (),
) -> str:
    proven = policy.generic_proof(field, mode)
    pending = nr.pending_claims(field, scenario, mode, aom_proof=aom, p=P)
    return null_reason_status(reason, proven, pending)[0]


def test_aom_register_newest_cited_non_commercial_row(tmp_path: Path) -> None:
    path = tmp_path / "r.csv"
    path.write_text(REGISTER, encoding="utf-8")
    sentences = nr.aom_scope_sentences(path)
    assert f"{AOM}: {nr.MIXED_TOTAL}" in sentences
    assert not any("200003325" in s or "241200187" in s for s in sentences)


@pytest.mark.parametrize("order", ["old-first", "new-first"])
def test_aom_register_ties_checked_at_newest_year_only(tmp_path: Path, order: str) -> None:
    old = "9,2015,1,1,a,p,published_network_context,m\n" * 2
    new = "9,2016,1,1,a,p,published_network_context,m\n"
    header = REGISTER.splitlines(keepends=True)[0]
    path = tmp_path / "r.csv"
    path.write_text(header + (old + new if order == "old-first" else new + old))
    assert any(s.startswith("AOM 9 (2016") for s in nr.aom_scope_sentences(path))
    path.write_text(header + new * 2)
    with pytest.raises(ValueError, match="2 cited 2016"):
        nr.aom_scope_sentences(path)


def test_aom_claims_pending_on_ps1_demand_only(tmp_path: Path) -> None:
    aom = _aom(tmp_path)
    claim = f"{AOM}: {nr.MIXED_TOTAL}"
    assert _status(claim, "time_benefit", aom=aom) == "pending"
    assert _status(claim, "time_benefit", mode="all", aom=aom) == "pending"
    assert _status(claim, "operating_cost", aom=aom) == "unmatched"
    assert _status(claim, "time_benefit", scenario="ps4", aom=aom) == "unmatched"
    wrong_year = claim.replace("2016", "2015")
    assert _status(wrong_year, "time_benefit", aom=aom) == "unmatched"


def test_demand_and_waiting_claims_bound_to_mode_and_scenario() -> None:
    assert _status(nr.DEMAND_BUS, "additional_trips") == "pending"
    assert _status(nr.DEMAND_BUS, "additional_trips", mode="all") == "unmatched"
    assert _status(nr.DEMAND_ALL, "additional_trips", mode="all") == "pending"
    assert _status(nr.WAITING_BUS, "time_benefit") == "pending"
    assert _status(nr.WAITING_BUS, "time_benefit", scenario="ps4") == "unmatched"
    assert _status(nr.WAITING_BUS, "additional_trips") == "unmatched"


def test_generic_reason_proves_and_specific_claim_does_not() -> None:
    generic = policy.APPRAISAL_DEPENDENCY_REASONS["operating_cost"][0]
    assert _status(generic, "operating_cost", scenario="ps4") == "proven"
    procurement, = nr.COST_BY_SCENARIO["ps4"]
    assert _status(procurement, "operating_cost", scenario="ps4") == "pending"
    assert _status(procurement, "operating_cost", scenario="ps2") == "unmatched"
    note = procurement.split(". ", 1)[1]
    assert _status(note, "operating_cost", scenario="ps4") == "unmatched"


def test_account_claims_only_on_ps1_account_fields_by_mode() -> None:
    assert _status(nr.ACCOUNTS_BUS, "bcr") == "pending"
    assert _status(nr.ACCOUNTS_BUS, "bcr", scenario="ps3") == "unmatched"
    assert _status(nr.ACCOUNTS_BUS, "bcr", mode="all") == "unmatched"
    assert _status(nr.ACCOUNTS_ALL, "pv_costs", mode="all") == "pending"
    fragment = "Cerema supplies standard-bus operating bounds."
    assert _status(fragment, "bcr") == "unmatched"


@pytest.mark.parametrize(
    ("route_type", "mode", "status"),
    [("2", "all", "pending"), ("100", "all", "pending"), ("2", "bus", "unmatched"),
     ("3", "all", "unmatched"), ("715", "all", "unmatched"), ("900", "all", "unmatched"),
     ("03", "all", "unmatched"), ("1500", "all", "unmatched"), ("7٠٠", "all", "unmatched")],
)
def test_route_type_claims(route_type: str, mode: str, status: str) -> None:
    reason = f"No applicable Cerema operating-cost rate for GTFS route type {route_type}."
    assert _status(reason, "operating_cost", mode=mode) == status


def test_cohort_and_fleet_claims_bound_to_emissions_by_mode() -> None:
    cohort = "Some below-target IRIS lack traced commercial vehicle-km."
    assert _status(cohort, "net_tonnes_saved") == "pending"
    assert _status(cohort, "net_tonnes_saved", mode="all") == "unmatched"
    assert _status(cohort, "additional_trips") == "unmatched"
    assert _status(nr.FLEET_BUS, "net_tonnes_saved") == "pending"
    assert _status(nr.FLEET_ALL, "net_tonnes_saved") == "unmatched"
    assert _status(nr.LINE_CLASS, "time_benefit") == "unmatched"


@pytest.mark.parametrize("kind", ["set", "re"])
def test_proof_entries_are_never_published_reasons(tmp_path: Path, kind: str) -> None:
    entry = _aom(tmp_path)[0] if kind == "set" else "re:.*"
    assert null_reason_status(entry, (entry,))[0] == "unmatched"


def test_unregistered_set_raises() -> None:
    with pytest.raises(ValueError, match="unregistered"):
        null_reason_status("x.", ("set:never-registered",))


def test_proof_set_keys_are_unambiguous() -> None:
    first = register_proof_set("fixture", ("Alpha.", "Beta."))
    second = register_proof_set("fixture", ("Alpha.\nBeta.",))
    assert first != second
    assert null_reason_status("Beta.", (second,))[0] == "unmatched"
    assert null_reason_status("Beta.", (first,))[0] == "proven"


def test_named_sensitivities_get_inventory_proof_only() -> None:
    result = policy.appraise(
        None, _parameters(), inventory_checked=True, scenario="ps4", mode="all",
    )
    for name, named in result["parameter_sensitivity"].items():
        assert "pending_null" not in named, name
        for proof in named["verified_null"].values():
            assert proof == (policy.NO_SCHEME, policy.APPRAISAL_REQUIRED), name
    assert result["pending_null"]["operating_cost"] == nr.COST_BY_SCENARIO["ps4"]
    low = result["sensitivity"]["low"]["verified_null"]["operating_cost"]
    assert policy.REASONS["operating_cost"] not in low  # Cerema central-estimate wording.


def test_calculation_specific_reasons_are_not_generic() -> None:
    assert policy.REASONS["vot"] not in policy.generic_proof("vot", "bus")
    service = policy.APPRAISAL_DEPENDENCY_REASONS["net_tonnes_saved"][0]
    assert "service activity" in service
    assert service in policy.generic_proof("net_tonnes_saved", "all")
    bus_tonnes = service.replace("service activity", "bus activity")
    assert bus_tonnes in policy.generic_proof("net_tonnes_saved", "bus")
    assert bus_tonnes not in policy.generic_proof("net_tonnes_saved", "all")
    assert "No scoped displaced car trips." not in policy.J3_TRIPS_REASONS
    assert not set(policy.BUS_EMISSIONS_REASONS) & set(policy.j3_emissions_reasons("all"))


def test_j3_price_nulls_checked_and_unusable_basis_unverified() -> None:
    p = _parameters()
    early = policy._carbon_stats(
        None, {}, p, screen={"opening_year": 2017, "price_year": 2022}, mode="bus",
    )
    assert policy.QUINET_2025_BEFORE in early["verified_null"]["carbon_price"]
    alternative = early["carbon_sensitivity"]["quinet_2019"]
    assert policy.QUINET_2019_PRODUCTION in alternative["verified_null"]["carbon_price"]
    assert "carbon_price" not in alternative["unverified"]
    unknown = policy._carbon_stats(
        None, {}, p, screen={"opening_year": 2027, "price_year": "unknown"}, mode="bus",
    )
    assert unknown["unverified"]["carbon_price"]
    assert unknown["carbon_sensitivity"]["quinet_2019"]["unverified"]["carbon_price"]
    assert "carbon_price" not in unknown.get("verified_null", {})
    for missing in (
        {"opening_year": 2027}, {"opening_year": 2027, "price_year": None},
        {}, {"price_year": "unknown"},
    ):
        absent = policy._carbon_stats(
            None, {}, p, screen=missing, mode="bus", inventory_checked=True,
        )
        assert absent["carbon_price"] is None
        alternative = absent["carbon_sensitivity"]["quinet_2019"]
        for payload in (absent, alternative):
            assert payload["unverified"]["carbon_price"]
            assert "carbon_price" not in payload.get("verified_null", {})
            # Missing tonnes still prove the null value; price wording is pending.
            assert policy.NO_J3_ACTIVITY in payload["verified_null"]["co2_value_k"]
        q19 = policy.QUINET_2019_PRODUCTION
        assert null_reason_status(
            q19, alternative["verified_null"]["co2_value_k"],
            alternative["pending_null"]["co2_value_k"],
        )[0] == "pending"
    # An unconvertible screen basis: the verifier's own tariff is missing, so the
    # exhibit's central fallback wording is checked.
    old_basis = policy._carbon_stats(
        None, {}, p, screen={"opening_year": 2027, "price_year": 2010}, mode="bus",
    )
    if old_basis["carbon_price"] is None:
        assert policy.SCREEN_PRICE_FALLBACK in old_basis["verified_null"]["carbon_price"]


def _parameters() -> dict:
    root = Path(__file__).resolve().parents[3]
    return policy._parameters(root / policy.PARAMETERS)


@pytest.mark.parametrize(
    ("reason", "status"),
    [
        (policy.APPRAISAL_DEPENDENCY_REASONS["operating_cost"][0], "PASS (verified null)"),
        (nr.COST_BY_SCENARIO["ps4"][0], "UNVERIFIED"),
        (f"{nr.COST_BY_SCENARIO['ps4'][0]} Invented reason.", "FAIL"),
    ],
)
def test_compare_section_statuses(reason: str, status: str) -> None:
    metric = SectionMetric(
        "ps4_franchise", "$.x", "SELECT 1", scopes=(Scope("bus", "all", "all"),),
    )
    with duckdb.connect() as db:
        actual = compare.query_section(
            db, "SELECT ?::JSON", metric,
            [f'{{"x": null, "unavailable": {{"x": "{reason}"}}}}'],
        )
    reference = compare.SectionObservation(
        None, policy.NO_SCHEME,
        verified_null=(policy.NO_SCHEME, *policy.APPRAISAL_DEPENDENCY_REASONS["operating_cost"]),
        pending_null=nr.COST_BY_SCENARIO["ps4"],
    )
    assert compare.compare_section("a", metric, actual, reference).status == status
