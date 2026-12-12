"""France null reasons: generic reasons prove, production-specific claims stay pending."""

from pathlib import Path

import duckdb
import pandas as pd
import pytest

from aequitas.verify import compare
from aequitas.verify.compare import null_reason_status, register_proof_set
from aequitas.verify.france import null_reasons as nr
from aequitas.verify.france import policy
from aequitas.verify.registry import Scope, SectionMetric

P = {
    "opex_mode_bounds": {"bus": [2, 6], "bhns": [4.5, 6], "tram": [6.5, 9.5], "metro": [7, 14]},
}
BAND = (0.084, 0.2277)
TCSP = "200000628"  # one TCSP network: operator-network scope
BUS = "200003325"  # two bus-only networks, one N.S., linked
LONE = "241200187"  # one bus-only network, not linked
AOM = f"AOM {TCSP} (2023, historical_operator_network_including_deadhead)"
BUS_AOM = f"AOM {BUS} (2023, historical_bus_km_including_deadhead)"
LONE_AOM = f"AOM {LONE} (2023, historical_bus_km_including_deadhead)"
UTPF = pd.DataFrame({
    "network": ["Tramville", "Busville", "Petitbus", "Seulbus", "Nobody"],
    "aom_siren": [TCSP, BUS, BUS, LONE, None],
    "bus_only": [False, True, True, True, True],
    "not_in_panel": [False, False, True, False, False],
    "trips_k": [1.0, 1.0, 1.0, 1.0, 1.0],
    "km_produced_k": [1.0, 1.0, 1.0, 1.0, 1.0],
    "page": ["24-25", "30-31", "36-37", "40", "41"],
})


def _claims(outside: frozenset[str] = frozenset({LONE})) -> tuple[tuple[str, ...], ...]:
    return nr.aom_scope_claims(UTPF, {TCSP, BUS}, deadhead_range=BAND, outside_band=outside)


def _aom(_tmp_path: Path | None = None) -> tuple[str, ...]:
    literals, patterns = _claims()
    return (register_proof_set(nr.AOM_SCOPE_SET, literals), *patterns)


def _status(
    reason: str, field: str, scenario: str = "ps1", mode: str = "bus",
    aom: tuple[str, ...] = (),
) -> str:
    proven = policy.generic_proof(field, mode)
    pending = nr.pending_claims(field, scenario, mode, aom_proof=aom, p=P)
    return null_reason_status(reason, proven, pending)[0]


def test_aom_scope_from_own_utpf_parse() -> None:
    literals, _ = _claims()
    assert f"{AOM}: {nr.MIXED_TOTAL}" in literals
    assert f"{BUS_AOM}: Reported bus-km include deadheading." in literals
    assert not any(s.startswith(f"AOM {BUS} (2023, historical_operator") for s in literals)
    assert not any("Nobody" in s or "None" in s for s in literals)  # no SIREN, no claim


def test_deadhead_band_sentence_only_for_listed_bus_aoms() -> None:
    band = nr.deadhead_band_sentence(BAND)
    assert band == (
        "Scheduled-to-outturn bus-km ratio is outside 77.2%–91.6%, the cited deadhead "
        "share range (8.4%–22.8%)."
    )
    literals, _ = _claims(frozenset({LONE, TCSP}))
    assert f"{LONE_AOM}: {band}" in literals
    assert not any(s.endswith(band) and BUS in s for s in literals)
    assert not any(s.endswith(band) and TCSP in s for s in literals)  # TCSP: no bus ratio


def test_aom_claims_pending_on_ps1_demand_only() -> None:
    aom = _aom()
    claim = f"{AOM}: {nr.MIXED_TOTAL}"
    assert _status(claim, "time_benefit", aom=aom) == "pending"
    assert _status(claim, "time_benefit", mode="all", aom=aom) == "pending"
    assert _status(claim, "operating_cost", aom=aom) == "unmatched"
    assert _status(claim, "time_benefit", scenario="ps4", aom=aom) == "unmatched"
    wrong_year = claim.replace("2023", "2016")
    assert _status(wrong_year, "time_benefit", aom=aom) == "unmatched"
    wrong_scope = f"{BUS_AOM.replace('bus_km', 'operator_network')}: {nr.MIXED_TOTAL}"
    assert _status(wrong_scope, "time_benefit", aom=aom) == "unmatched"


@pytest.mark.parametrize(
    ("sentence", "status"),
    [
        (f"{BUS_AOM}: UTPF 2023 marks network Petitbus N.S. (not retained for ratios, data may "
         "be biased), pp. 36-37.", "pending"),
        (f"{BUS_AOM}: UTPF 2023 marks network Petitbus N.S. (not retained for ratios, data may "
         "be biased), pp. 36–37.", "pending"),
        (f"{BUS_AOM}: UTPF 2023 marks network Busville N.S. (not retained for ratios, data may "
         "be biased), pp. 30-31.", "unmatched"),  # Busville is in the panel
        (f"{BUS_AOM}: UTPF 2023 marks network Petitbus N.S. (not retained for ratios, data may "
         "be biased), pp. 30-31.", "unmatched"),  # wrong page
        (f"{LONE_AOM}: Not every network of this AOM is linked to a GTFS feed in the link "
         "table.", "pending"),
        (f"{BUS_AOM}: Not every network of this AOM is linked to a GTFS feed in the link "
         "table.", "pending"),  # linked, but two networks
        (f"{AOM}: Not every network of this AOM is linked to a GTFS feed.", "unmatched"),
        ("Network totals are not summed or split without a reviewed route scope for each.",
         "pending"),
        ("The publication gives no bus split, so boardings are not apportioned.", "pending"),
        (f"{AOM}: Needs a cited bus split (operator report or CRC).", "pending"),
        ("Network totals mix standard bus and BHNS lines, per the census.", "pending"),
        ("Network totals mix standard bus and BHNSX.", "unmatched"),
        ("Needs a cited standard-bus split for each network.", "pending"),
        ("The Cerema BHNS census is built from AOM and operator declarations and may omit "
         "lines opened since.", "pending"),
        ("AOM 999999999 (2023, historical_bus_km_including_deadhead): Reported bus-km include "
         "deadheading.", "unmatched"),
    ],
)
def test_utpf_follow_ons_and_heads(sentence: str, status: str) -> None:
    assert _status(sentence, "time_benefit", aom=_aom()) == status


def test_bhns_census_caveat_on_ps1_operating_cost_only() -> None:
    caveat = (
        "The Cerema BHNS census is built from AOM and operator declarations and may omit "
        "lines."
    )
    assert _status(f"{nr.LINE_CLASS} {caveat}", "operating_cost") == "pending"
    assert _status(caveat, "operating_cost", mode="all") == "pending"
    assert _status(caveat, "operating_cost", scenario="ps2") == "unmatched"
    assert _status(caveat, "time_benefit") == "unmatched"


def test_no_utpf_rows_no_claims() -> None:
    empty = UTPF[UTPF["aom_siren"].isna()]
    assert nr.aom_scope_claims(empty, set(), deadhead_range=BAND) == ((), ())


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
    assert result["pending_null"]["operating_cost"] == (
        *nr.COST_BY_SCENARIO["ps4"], *nr.RETENDER,
    )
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


def _matches(sentence: str, patterns: tuple[str, ...]) -> bool:
    import re

    return any(re.fullmatch(p[3:], sentence) for p in patterns if p.startswith("re:"))


def test_census_bhns_line_makes_a_bus_only_aom_network_scope() -> None:
    literals, patterns = nr.aom_scope_claims(
        UTPF, {TCSP, BUS, LONE}, deadhead_range=BAND, census={LONE: ["Ligne A"]},
    )
    lone_net = f"AOM {LONE} (2023, historical_operator_network_including_deadhead)"
    assert f"{lone_net}: {nr.MIXED_TOTAL}" in literals
    claim = (
        "UTPF 2023 prints no TCSP icon for network Seulbus, but the Cerema BHNS census lists "
        "Ligne A there (bhns_routes.csv)."
    )
    assert _matches(f"{lone_net}: {claim}", patterns)
    assert _matches(claim, patterns)  # after an all-mode lead sentence
    # Another network's name is not proven.
    assert not _matches(claim.replace("Seulbus", "Tramville"), patterns)


def test_icon_several_networks_and_unlinked_follow_on() -> None:
    _, patterns = _claims()
    icon = (
        "UTPF 2023 prints the TCSP icon for network Tramville (the icon, not a mode census), "
        "so network totals may include non-bus or BHNS modes."
    )
    assert _matches(f"{AOM}: {icon}", patterns)
    # Two networks keep bus scope: the row is withheld before any scope test.
    several = "UTPF 2023 prints several networks for this AOM (Busville; Petitbus)."
    assert _matches(f"{BUS_AOM}: {several}", patterns)
    assert not _matches(f"{AOM}: {several}", patterns)
    assert _matches("Unlinked: Seulbus.", patterns)
    assert not _matches("Unlinked: Tramville.", patterns)


def test_bhns_census_attributed_through_own_feed_owner() -> None:
    census = pd.DataFrame({"feed": ["10", "99"], "census_line": ["Ligne A", "Ligne Z"]})
    assert nr.bhns_by_aom(census, {LONE: (10, 11)}) == {LONE: ["Ligne A"]}


FLEET_SIZE = (
    "Needs the scheme fleet size (buses to buy), tax accounts and a complete benefit stream "
    "for a benefit-cost ratio."
)
RETENDER = (
    "No published change in bus operating costs after re-tendering.",
    "The Ministry gives no figure (Sénat question, July 2026) and the rail forecast does not "
    "transfer to bus.",
)
UNMATCHED_ROUTE = "No screened route is matched to a local published value."


def _absence(
    reason: str, field: str, p: dict, scenario: str = "ps1", mode: str = "all",
) -> str:
    pending = nr.pending_claims(field, scenario, mode, aom_proof=(), p=p)
    return null_reason_status(reason, policy.generic_proof(field, mode), pending)[0]


def _no_rate(route_type: int, family: str, unit: str) -> str:
    return (
        f"No applicable operating-cost rate for GTFS route type {route_type}: "
        f"no national {family} value per {unit}."
    )


def test_fleet_size_claim_needs_a_yaml_without_a_fleet_size_input() -> None:
    p = _parameters()
    for field in ("bcr", "npv", "pv_costs", "pv_benefits", "pv_net_public_expenditure"):
        for mode in ("bus", "all"):
            assert _absence(FLEET_SIZE, field, p, mode=mode) == "pending"
    assert _absence(FLEET_SIZE, "bcr", p, scenario="ps4") == "unmatched"
    assert _absence(FLEET_SIZE, "time_benefit", p) == "unmatched"
    for extra in ({"j2_fleet_size": 12}, {"scheme": {"buses_to_buy": 12}}):
        assert _absence(FLEET_SIZE, "bcr", p | extra) == "unmatched"
    assert _absence(FLEET_SIZE, "bcr", {"opex_mode_bounds": {}}) == "unmatched"


@pytest.mark.parametrize("mode", ["bus", "all"])
def test_j2_present_values_admit_fleet_size_claim_without_a_scheme(mode: str) -> None:
    p = _parameters()
    j2 = policy.appraise(None, p, inventory_checked=True, scenario="ps1", mode=mode)
    for field in ("pv_benefits", "pv_net_public_expenditure"):
        assert FLEET_SIZE in j2["pending_null"][field]
        assert FLEET_SIZE not in j2["verified_null"][field]
    other = policy.appraise(None, p, inventory_checked=True, scenario="ps4", mode=mode)
    for field in ("pv_benefits", "pv_net_public_expenditure"):
        assert FLEET_SIZE not in other.get("pending_null", {}).get(field, ())


def test_retender_claims_need_a_null_yaml_input() -> None:
    p = _parameters()
    key = "ps4_opex_change_after_retender"
    for sentence in (*RETENDER, " ".join(RETENDER)):
        assert _absence(sentence, "operating_cost", p, scenario="ps4") == "pending"
        assert _absence(sentence, "operating_cost", p, scenario="ps2") == "unmatched"
        assert _absence(sentence, "bcr", p, scenario="ps4") == "unmatched"
        published = p | {key: -5.0}
        assert _absence(sentence, "operating_cost", published, scenario="ps4") == "unmatched"
        missing = {k: v for k, v in p.items() if k != key}
        assert _absence(sentence, "operating_cost", missing, scenario="ps4") == "unmatched"


@pytest.mark.parametrize(
    ("route_type", "family", "unit", "key"),
    [
        (2, "rail", "train-km", "opex_rate_route_type_2"),
        (100, "rail", "train-km", "opex_rate_route_type_2"),
        (200, "coach", "coach-km", "opex_rate_route_type_200"),
        (204, "coach", "coach-km", "opex_rate_route_type_200"),
    ],
)
def test_no_national_rate_claims_need_a_null_national_value(
    route_type: int, family: str, unit: str, key: str,
) -> None:
    p = _parameters()
    claim = _no_rate(route_type, family, unit)
    assert _absence(claim, "operating_cost", p) == "pending"
    assert _absence(claim, "operating_cost", p, mode="bus") == "unmatched"
    assert _absence(claim, "operating_cost", p, scenario="ps2") == "unmatched"
    priced = p | {key: p[key] | {"national": 20.0}}
    assert _absence(claim, "operating_cost", priced) == "unmatched"
    own = p | {f"opex_rate_route_type_{route_type}": {"national": 20.0, "local": []}}
    assert _absence(claim, "operating_cost", own) == "unmatched"
    unresearched = {k: v for k, v in p.items() if k != key}
    assert _absence(claim, "operating_cost", unresearched) == "unmatched"


def test_no_national_rate_claim_names_the_right_family_and_type() -> None:
    p = _parameters()
    for wrong in (
        _no_rate(2, "coach", "coach-km"),
        _no_rate(200, "rail", "train-km"),
        _no_rate(3, "rail", "train-km"),
        _no_rate(4, "coach", "coach-km"),
    ):
        assert _absence(wrong, "operating_cost", p) == "unmatched"


def test_unmatched_route_claim_needs_local_only_rates() -> None:
    p = _parameters()
    combined = f"{_no_rate(2, 'rail', 'train-km')} {UNMATCHED_ROUTE}"
    assert _absence(UNMATCHED_ROUTE, "operating_cost", p) == "pending"
    assert _absence(combined, "operating_cost", p) == "pending"
    assert _absence(UNMATCHED_ROUTE, "operating_cost", p, mode="bus") == "unmatched"
    assert _absence(UNMATCHED_ROUTE, "bcr", p) == "unmatched"
    priced = p | {"opex_rate_route_type_2": p["opex_rate_route_type_2"] | {"national": 20.0}}
    assert _absence(UNMATCHED_ROUTE, "operating_cost", priced) == "unmatched"
    empty = {k: v for k, v in p.items() if not k.startswith("opex_rate_route_type_")}
    assert _absence(UNMATCHED_ROUTE, "operating_cost", empty) == "unmatched"
