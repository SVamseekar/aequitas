"""Production-specific null reasons that France Method A admits as pending.

A published null passes as a verified null only when its reason is one of the
verifier's own generic reasons for that field (policy.APPRAISAL_DEPENDENCY_REASONS
and REASONS), which the empty reviewed-appraisal inventory proves. Production
often names a more specific prerequisite instead: the scope's AOM outturn,
line classification, route types, cohort vehicle-km, fleet emissions, accounts
or a source search. The empty inventory cannot prove those claims, so each is
admitted only on the field, scenario and mode whose calculation publishes it,
and the check reports UNVERIFIED until scoped contributor evidence (A7 schedule
retention) can prove it.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pandas as pd

# Field-level reasons of the verifier's own UTPF 2023 per-AOM calibration
# (policy.utpf_calibration). Written by the verifier; production text is never read.
UTPF_NO_SIREN = "UTPF 2023 network has no single AOM SIREN in network_aom.csv."
UTPF_MULTIMODAL = (
    "UTPF 2023 prints the TCSP icon (tram, metro or BHNS) for a network of this AOM and no "
    "cited bus split exists; boardings are not apportioned."
)
UTPF_VALUE_MISSING = "UTPF 2023 prints no usable trips or km produced for a network of this AOM."
UTPF_NOT_IN_PANEL = (
    "UTPF 2023 marks a network of this AOM N.S. (not retained for ratios; data may be "
    "biased), so no rate is drawn from it."
)
UTPF_GTFS_UNMAPPED = "No raw GTFS feed is mapped to this AOM."
UTPF_GTFS_WINDOW = "Raw GTFS calendar does not cover the whole annual window."
UTPF_GTFS_NO_BUS = "Raw GTFS has no scheduled bus km in the annual window."
UTPF_GTFS_UNTRACED = (
    "Raw GTFS has a scheduled bus trip with no measurable length or run count (stop missing "
    "from stops.txt, no stop_times, or a non-positive frequencies.txt headway)."
)
UTPF_DEADHEAD_SCOPE = (
    "Implied deadhead share (1 - scheduled commercial km / UTPF km produced) is outside the "
    "cited deadhead share range."
)
UTPF_TCU_MISSING = "No Cerema TCU 2016 trips and vehicle-km for this AOM (sensitivity only)."

# Field-level reasons of the verifier's own AOM -> GTFS feed map (feed_links), built
# from transport.data.gouv.fr dataset metadata. A dataset links its AOM only when it
# is public transit, carries the "urban" sub-type and has exactly one legal owner.
FEED_NOT_TRANSIT = "PAN dataset is not of type public-transit."
FEED_NOT_URBAN = "PAN dataset does not carry the urban sub-type."
FEED_NO_OWNER = "PAN dataset lists no legal owner with a SIREN."
FEED_SHARED_OWNER = "PAN dataset lists more than one legal owner, so no single AOM owns it."
FEED_NO_GTFS = "PAN dataset has no GTFS resource of its own."
FEED_NOT_HARVESTED = (
    "A GTFS resource linked to this AOM is not in the 2026-12-02 harvest, so its "
    "scheduled km would be incomplete."
)


def feed_not_on_disk(dataset_ids: Iterable[str]) -> str:
    """Reason for an AOM whose sole-owner urban PAN datasets have no harvested file."""
    names = ", ".join(sorted(dataset_ids))
    return (
        f"Sole-owner urban PAN dataset {names} has no GTFS resource in "
        "nap_gtfs_manifest.json with a file on disk."
    )

COMMERCIAL_SCOPE = "urban_regular_bus_commercial"
UTPF_YEAR = 2023
# Scope of one AOM's UTPF 2023 outturn, from the verifier's own TCSP icon parse
# (policy.load_utpf). UTPF km produced include deadhead (p.48 Lexique): bus-only
# networks report bus km with deadhead; a TCSP network reports every mode.
BUS_DEADHEAD = "historical_bus_km_including_deadhead"
NETWORK_DEADHEAD = "historical_operator_network_including_deadhead"

MIXED_TOTAL = (
    "Reported total covers more than regular bus (multimodal, school or demand-responsive "
    "services) and the source publishes no bus split."
)
SCOPE_SENTENCES = {
    BUS_DEADHEAD: ("Reported bus-km include deadheading.",),
    NETWORK_DEADHEAD: (
        "Network mileage includes deadheading and needs a scope-matched commercial split.",
        MIXED_TOTAL,
    ),
}
# Follow-on sentences that restate what a non-commercial row lacks.
SCOPE_COMPANIONS = (
    "Needs bus-only boardings and bus-km.",
    "Commercial bus-km or a sourced deadhead adjustment is needed for comparison with "
    "scheduled commercial bus-km.",
)
# Follow-ons for an AOM whose UTPF network prints the TCSP icon: no bus split.
UTPF_SPLIT_COMPANIONS = (
    "The publication gives no bus split, so boardings are not apportioned.",
    "Needs a cited bus split (operator report or CRC).",
)
# Follow-on for an AOM with more than one UTPF network.
UTPF_SUM_COMPANION = (
    "Network totals are not summed or split without a reviewed route scope for each."
)
# Claim heads (FR-10 diag-2 group 1). The verifier checks the claim that each head
# makes; the rest of the published sentence is free detail.
BHNS_MIX_HEAD = "Network totals mix standard bus and BHNS"
BHNS_SPLIT_HEAD = "Needs a cited standard-bus split"
BHNS_CENSUS_GAPS_HEAD = (
    "The Cerema BHNS census is built from AOM and operator declarations and may omit lines"
)
NOT_LINKED_HEAD = "Not every network of this AOM is linked to a GTFS feed"
ICON_HEAD = "UTPF 2023 prints the TCSP icon for network {name}"
CENSUS_HEAD = "UTPF 2023 prints no TCSP icon for network {name}"
SEVERAL_HEAD = "UTPF 2023 prints several networks for this AOM"
NOT_IN_PANEL_HEAD = (
    "UTPF 2023 marks network {name} N.S. (not retained for ratios, data may be biased), "
)


def _head(text: str) -> str:
    """Regex for a sentence that starts with ``text`` and ends at a word boundary."""
    return re.escape(text) + r"(?:\W.*)?"


def _pages(page: str) -> str:
    """Regex for the UTPF page cell as printed: p. 12 or pp. 24-25 (hyphen or en dash)."""
    parts = [re.escape(part.strip()) for part in re.split(r"[-–]", page) if part.strip()]
    return r"pp?\. " + "[-–]".join(parts) + r"\.?"


def deadhead_band_sentence(share_range: Sequence[float]) -> str:
    """Scope check for a scheduled-to-outturn ratio outside one minus the deadhead band."""
    low, high = sorted(float(v) for v in share_range)
    return (
        f"Scheduled-to-outturn bus-km ratio is outside {(1 - high) * 100:.1f}%–"
        f"{(1 - low) * 100:.1f}%, the cited deadhead share range ({low * 100:.1f}%–"
        f"{high * 100:.1f}%)."
    )


def aom_scope_claims(
    utpf: pd.DataFrame,
    linked: Collection[str],
    *,
    deadhead_range: Sequence[float],
    outside_band: Collection[str] = (),
    census: Mapping[str, Sequence[str]] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """AOM outturn claims from the verifier's own UTPF 2023 parse: (literals, patterns).

    ``utpf`` is ``policy.load_utpf`` output. Scope per AOM: any TCSP network makes it
    NETWORK_DEADHEAD, else BUS_DEADHEAD. ``linked`` is the verifier's own PAN feed map
    (``feed_links.aom_scope``); an AOM outside it, or with more than one UTPF network,
    may say that not every network is linked. ``outside_band`` holds the bus-only AOMs
    whose own scheduled GTFS km over UTPF km produced lies outside one minus the
    deadhead band. ``census`` maps a SIREN to its Cerema BHNS census lines, matched
    through the verifier's own feed map (``bhns_by_aom``); such an AOM is network scope
    too. Patterns (``re:`` entries) cover a page cell or a claim head.
    """
    census = census or {}
    rows = utpf.dropna(subset=["aom_siren"])
    literals: list[str] = []
    patterns: list[str] = []
    scoped: dict[str, list[str]] = {}
    unlinked: dict[str, list[str]] = {}
    unlinked_networks: list[str] = []
    multimodal = several = False
    band = deadhead_band_sentence(deadhead_range)
    for siren, group in rows.groupby("aom_siren", sort=True):
        aom = str(siren)
        icon = not bool(group["bus_only"].all())
        # Several networks withhold the row before any scope test, so it keeps bus scope.
        mixed = len(group) == 1 and (icon or aom in census)
        scope = NETWORK_DEADHEAD if mixed else BUS_DEADHEAD
        prefix = f"AOM {aom} ({UTPF_YEAR}, {scope}): "
        # In an all-mode reason the claim can follow a lead sentence, without the prefix.
        own = f"(?:{re.escape(prefix)})?"
        for network, bus_only in group[["network", "bus_only"]].itertuples(index=False):
            if not bus_only:
                patterns.append("re:" + own + _head(ICON_HEAD.format(name=network)))
            elif aom in census:
                patterns.append("re:" + own + _head(CENSUS_HEAD.format(name=network)))
        if len(group) > 1:
            patterns.append("re:" + own + _head(SEVERAL_HEAD))
        scoped.setdefault(scope, []).append(aom)
        literals.extend(prefix + text for text in SCOPE_SENTENCES[scope])
        if scope == BUS_DEADHEAD and aom in outside_band:
            literals.append(prefix + band)
        multimodal |= scope == NETWORK_DEADHEAD
        several |= len(group) > 1
        if aom not in linked or len(group) > 1:
            unlinked.setdefault(scope, []).append(aom)
            unlinked_networks.extend(group["network"])
        for network, page in group.loc[group["not_in_panel"], ["network", "page"]].itertuples(
            index=False
        ):
            head = NOT_IN_PANEL_HEAD.format(name=network)
            patterns.append("re:" + re.escape(prefix + head) + _pages(str(page)))
    if not literals:
        return (), ()
    for scope, aoms in sorted(unlinked.items()):
        names = "|".join(map(re.escape, aoms))
        lead = re.escape(f"({UTPF_YEAR}, {scope}): ")
        patterns.append(f"re:AOM (?:{names}) {lead}{_head(NOT_LINKED_HEAD)}")
    companions = list(SCOPE_COMPANIONS)
    heads: list[str] = []
    if multimodal:
        companions.extend(UTPF_SPLIT_COMPANIONS)
        heads.extend((BHNS_MIX_HEAD, BHNS_SPLIT_HEAD, BHNS_CENSUS_GAPS_HEAD))
    if several:
        companions.append(UTPF_SUM_COMPANION)
    literals.extend(companions)
    # A follow-on may also carry one of these AOMs' prefixes.
    names = "|".join(re.escape(aom) for aoms in scoped.values() for aom in aoms)
    scopes = "|".join(sorted(scoped))
    lead = rf"(?:AOM (?:{names}) \({UTPF_YEAR}, (?:{scopes})\): )?"
    patterns.extend(f"re:{lead}{re.escape(text)}" for text in companions)
    patterns.extend(f"re:{lead}{_head(text)}" for text in heads)
    if unlinked_networks:
        # The NOT_LINKED follow-on names the AOM's networks without a feed.
        nets = "|".join(sorted(map(re.escape, set(unlinked_networks))))
        patterns.append(f"re:{lead}Unlinked: (?:{nets})(?:; (?:{nets}))*\\.?")
    return tuple(literals), tuple(patterns)


def bhns_by_aom(
    census: pd.DataFrame, resources: Mapping[str, Sequence[int]]
) -> dict[str, list[str]]:
    """SIREN -> Cerema BHNS census lines whose GTFS feed the AOM owns (own feed map)."""
    owner = {int(rid): siren for siren, ids in resources.items() for rid in ids}
    out: dict[str, set[str]] = {}
    for feed, line in census[["feed", "census_line"]].itertuples(index=False):
        if (siren := owner.get(int(feed))) is not None:
            out.setdefault(siren, set()).add(str(line))
    return {siren: sorted(lines) for siren, lines in out.items()}

# Production-specific prerequisites. None is proven by the empty appraisal
# inventory alone: each names the scope's own outturn, timetable, cohort or
# search evidence. They are accepted only as pending (UNVERIFIED) and only on
# the field, scenario and mode whose calculation publishes them.
DEMAND_ALL = (
    "Needs scope-matched commercial mileage and boarding outturn plus a service-response "
    "elasticity for each contributing mode."
)
DEMAND_BUS = (
    "Needs regular-bus boardings (journeys/year) and commercial bus vehicle-km/year for the "
    "same operating scope of each contributing AOM, aligned with the reference timetable."
)
WAITING_BUS = (
    "Needs boarding-eligible scheduled intervals (minutes) or a local waiting study in the "
    "selected IRIS, plus annual bus boardings for the opening year."
)
WAITING_ALL = (
    "Needs boarding-eligible scheduled intervals (minutes) or a local waiting study in the "
    "selected IRIS, plus annual public transport boardings for the opening year."
)
# Each scenario's own operating-cost prerequisite. The procurement claim and
# its search note match only together, as one published reason.
COST_BY_SCENARIO = {
    "ps2": (
        "The after-19:00 cohort needs annual incremental vehicle-km by service mode from an "
        "opening-year timetable serving the selected IRIS.",
    ),
    "ps3": (
        "Needs incremental TAD passenger trips/year and the contract operating cost in EUR "
        "per trip or EUR per year, with its price year, for the opening-year rural service.",
    ),
    "ps4": (
        "No published change in operating costs for the selected AOMs. Searched the IGF IDFM "
        "review and the CRC Occitanie Montpellier concession review.",
    ),
}
LINE_CLASS = "Needs an official line classification as standard bus or BHNS."
# Caveat on the Cerema BHNS census behind that classification (a pattern entry).
BHNS_CENSUS_GAPS = "re:" + _head(BHNS_CENSUS_GAPS_HEAD)
HEADWAY_BUS = (
    "Needs timed weekday headways in minutes and annual bus vehicle-km in below-target "
    "F-EDI decile-1 IRIS."
)
HEADWAY_ALL = (
    "Needs timed weekday headways and traced annual public transport vehicle-km in "
    "below-target F-EDI decile-1 IRIS."
)
# Cohort coverage of the PS1 frequency screen.
COHORT = (
    "Some below-target IRIS lack traced commercial vehicle-km.",
    "Some schedules in the below-target cohort are excluded.",
    "Needs observed headways and commercial vehicle-km.",
)
FLEET_BUS = "Needs a cited emissions factor per vehicle-km for the added bus fleet."
FLEET_ALL = "Needs reviewed emissions covering the added service mix."
# With the cited fleet factor, net bus tonnes wait only on avoided car vehicle-km.
CAR_DIVERSION = (
    "Needs scope-matched published car-diversion evidence for the added service and cohort."
)
# Accounts of the reviewed PS1 appraisal feeding J2.
ACCOUNTS_ALL = (
    "Needs reviewed capital, residual value, operating costs, fares, taxes and complete "
    "benefits for the selected service modes."
)
ACCOUNTS_BUS = (
    "Searched Cerema/DGITM guidance and published AOM delegated-service accounts. Cerema "
    "supplies standard-bus operating bounds. No reviewed matching capital, residual value, "
    "fare, tax or complete benefit stream is available for this scheme."
)
ACCOUNT_FIELDS = {"bcr", "pv_costs", "pv_benefits", "pv_net_public_expenditure"}
# GTFS route types the verifier admits for all public transport (area.ALL_TYPES).
ADMITTED_ALL_TYPES = frozenset(
    {0, 1, 2, 3, 4, 5, 6, 7, 11, 12, *range(100, 300), *range(400, 500), *range(700, 800),
     *range(900, 1000)}
)
AOM_SCOPE_SET = "france-aom-outturn-scope"


def costed_route_types(p: Mapping[str, Any]) -> frozenset[int]:
    """GTFS route types that map to a Cerema operating-cost row (bus, BHNS, tram, metro).

    Re-stated from the GTFS reference (extended types 700-799 bus, 900-906 tram,
    401-402 metro, 11 trolleybus), not imported from production.
    """
    modes = set(p["opex_mode_bounds"])
    types: set[int] = set()
    if "bus" in modes:
        types |= {3, 11, *range(700, 800)}
    if "tram" in modes:
        types |= {0, 900, 901, 902, 903, 906}
    if "metro" in modes:
        types |= {1, 401, 402}
    return frozenset(types)


def route_type_sentences(p: Mapping[str, Any]) -> tuple[str, ...]:
    """Literal claims for admitted all-mode route types with no Cerema cost row."""
    return tuple(
        f"No applicable Cerema operating-cost rate for GTFS route type {route_type}."
        for route_type in sorted(ADMITTED_ALL_TYPES - costed_route_types(p))
    )


# FR-03c absences (research/20261211-fr-j2.md, 20261211-fr-co2-opex.md). Each claim is
# admitted only while france.yaml, read as data, still shows the absence it names.
FLEET_SIZE = (
    "Needs the scheme fleet size (buses to buy), tax accounts and a complete benefit stream "
    "for a benefit-cost ratio."
)
FLEET_SIZE_FIELDS = {"bcr", "npv", "pv_costs", "pv_benefits", "pv_net_public_expenditure"}
RETENDER_KEY = "ps4_opex_change_after_retender"
RETENDER = (
    "No published change in bus operating costs after re-tendering.",
    "The Ministry gives no figure (Sénat question, July 2026) and the rail forecast does not "
    "transfer to bus.",
)
RATE_PREFIX = "opex_rate_route_type_"
# Route type -> (yaml entry researched for its family, family, unit of the missing rate).
RATE_FAMILIES = {
    **{t: (f"{RATE_PREFIX}2", "rail", "train-km") for t in (2, 100)},
    **{t: (f"{RATE_PREFIX}200", "coach", "coach-km") for t in (200, 204)},
}
UNMATCHED_ROUTE = "No screened route is matched to a local published value."


def _names_fleet_size(node: object) -> bool:
    """Whether any parameter name or value key in ``node`` names a fleet size."""
    if isinstance(node, Mapping):
        return any(
            re.search("fleet|buses", str(key), re.IGNORECASE) or _names_fleet_size(value)
            for key, value in node.items()
        )
    return isinstance(node, (list, tuple)) and any(map(_names_fleet_size, node))


def _no_national(p: Mapping[str, Any], key: str) -> bool:
    """``key`` is a researched rate entry whose national value is null."""
    entry = p.get(key)
    return isinstance(entry, Mapping) and "national" in entry and entry["national"] is None


def _rate_claims(p: Mapping[str, Any]) -> tuple[str, ...]:
    claims = []
    for route_type, (family_key, family, unit) in sorted(RATE_FAMILIES.items()):
        own = f"{RATE_PREFIX}{route_type}"
        if not _no_national(p, family_key) or (own in p and not _no_national(p, own)):
            continue
        claims.append(
            f"No applicable operating-cost rate for GTFS route type {route_type}: "
            f"no national {family} value per {unit}."
        )
    keys = [key for key in p if key.startswith(RATE_PREFIX)]
    if keys and all(_no_national(p, key) and p[key].get("local") for key in keys):
        claims.append(UNMATCHED_ROUTE)  # france.yaml holds local rates only.
    return tuple(claims)


def absence_claims(
    field: str, scenario: str | None, mode: str, p: Mapping[str, Any]
) -> tuple[str, ...]:
    """FR-03c claims that france.yaml currently supports for one calculation."""
    if scenario == "ps1" and field in FLEET_SIZE_FIELDS:
        # An empty parameter set proves nothing: the cited bus price must be there.
        return (FLEET_SIZE,) if "j2_bus_capex" in p and not _names_fleet_size(p) else ()
    if field != "operating_cost":
        return ()
    if scenario == "ps4" and RETENDER_KEY in p and p[RETENDER_KEY] is None:
        return RETENDER
    if scenario == "ps1" and mode != "bus":
        return _rate_claims(p)
    return ()


def pending_claims(
    field: str,
    scenario: str | None,
    mode: str,
    *,
    aom_proof: Iterable[str],
    p: Mapping[str, Any],
) -> tuple[str, ...]:
    """Production-specific claims admitted as UNVERIFIED for one calculation.

    ``field`` is the appraisal or j3 field, ``scenario`` the PS appraisal that
    computes it (J1, J2, J3 and G5 use PS1), ``mode`` the scope's service set.
    Named parameter sensitivities never receive these claims.
    """
    return (
        *_prerequisite_claims(field, scenario, mode, aom_proof=aom_proof, p=p),
        *absence_claims(field, scenario, mode, p),
    )


def _prerequisite_claims(
    field: str,
    scenario: str | None,
    mode: str,
    *,
    aom_proof: Iterable[str],
    p: Mapping[str, Any],
) -> tuple[str, ...]:
    """Claims naming the calculation's own prerequisites."""
    bus = mode == "bus"
    if scenario == "ps1" and field in {"additional_trips", "time_benefit"}:
        claims = [DEMAND_BUS if bus else DEMAND_ALL]
        if field == "time_benefit":
            claims.append(WAITING_BUS if bus else WAITING_ALL)
        claims.extend(aom_proof)  # Contributing AOMs report for every service set.
        return tuple(claims)
    if field == "operating_cost":
        if scenario == "ps1":
            if bus:
                return (LINE_CLASS, BHNS_CENSUS_GAPS, HEADWAY_BUS)
            return (LINE_CLASS, BHNS_CENSUS_GAPS, HEADWAY_ALL, *route_type_sentences(p))
        return COST_BY_SCENARIO.get(scenario or "", ())
    if scenario == "ps1" and field in {"net_tonnes_saved", "carbon_benefit", "j3_emissions"}:
        return (FLEET_BUS, CAR_DIVERSION, *COHORT) if bus else (FLEET_ALL,)
    if scenario == "ps1" and field in ACCOUNT_FIELDS:
        return (ACCOUNTS_BUS,) if bus else (ACCOUNTS_ALL,)
    return ()
