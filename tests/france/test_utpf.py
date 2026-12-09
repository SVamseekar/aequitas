"""UTPF Chiffres clés 2023 per-network table (FR-02).

Published figures below are read off the cited pages of
data/raw/france/schemes/utpf/utpf2025_chiffres_cles_2023.pdf.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pandas as pd
import pytest

from aequitas.france.utpf import (
    CROSSWALK_COLUMNS,
    NETWORK_COLUMNS,
    UNMATCHED_REASONS,
    VALUE_COLUMNS,
    UtpfError,
    build_crosswalk,
    class_reconciliation,
    cog_current_names,
    crosswalk_from_cerema,
    load_utpf,
    norm_name,
)

RAW = Path("data/raw/france")
UTPF = RAW / "schemes" / "utpf"
needs_utpf = pytest.mark.skipif(
    not (UTPF / "utpf_2023_networks.csv").is_file(), reason="UTPF raw files not on disk"
)

# Printed class totals, in thousands: p.24-25 (class 1), p.30-31 (class 2), p.40-41 (class 3);
# the same figures are repeated, in millions, in the p.13 summary table.
PUBLISHED = {
    1: {"n": 27, "km_produced_k": 530_234, "trips_k": 2_098_920},
    2: {"n": 51, "km_produced_k": 233_039, "trips_k": 439_903},
    3: {"n": 61, "km_produced_k": 77_810, "trips_k": 101_611},
}
# p.13 "Total province (139 réseaux)", in millions.
PROVINCE_KM_M, PROVINCE_TRIPS_M = 841, 2_640


@pytest.fixture(scope="module")
def utpf() -> pd.DataFrame:
    return load_utpf(RAW)


# --------------------------------------------------------------------------- real data


@pytest.mark.requires_data
@needs_utpf
def test_utpf_has_139_networks(utpf: pd.DataFrame) -> None:
    # 150 printed rows (27 + 54 + 69 members); 139 in the published panel (p.23).
    assert len(utpf) == 150
    assert utpf["network"].is_unique
    assert utpf.groupby("utpf_class").size().to_dict() == {1: 27, 2: 54, 3: 69}
    panel = utpf[utpf["in_class_total"]]
    assert len(panel) == 139
    assert panel.groupby("utpf_class").size().to_dict() == {k: v["n"] for k, v in PUBLISHED.items()}
    assert int(utpf["not_in_panel"].sum()) == 12


@pytest.mark.requires_data
@needs_utpf
@pytest.mark.parametrize("klass", [2, 3])
def test_utpf_sums_match_published_totals(utpf: pd.DataFrame, klass: int) -> None:
    rows = utpf[utpf["in_class_total"] & utpf["utpf_class"].eq(klass)]
    slack = 0.5 * len(rows) + 0.5  # each printed value and the total are rounded to the thousand
    for col in ("km_produced_k", "trips_k"):
        assert rows[col].notna().all(), col
        assert abs(float(rows[col].sum()) - PUBLISHED[klass][col]) <= slack, col


@pytest.mark.requires_data
@needs_utpf
def test_utpf_class1_rows_do_not_sum_to_printed_total(utpf: pd.DataFrame) -> None:
    """p.23 prints "27 réseaux de classe 1 sur 27" and no class 1 row is italic, so the
    PDF does not explain why the 27 rows overshoot the printed total. The loader flags
    the class instead of claiming a cause, and keeps every row as printed."""
    rows = utpf[utpf["utpf_class"].eq(1)]
    assert len(rows) == 27 and rows["in_class_total"].all() and not rows["not_in_panel"].any()
    assert float(rows["trips_k"].sum()) == 2_118_376
    assert float(rows["km_produced_k"].sum()) == 541_880
    assert not rows["total_reconciles"].any()
    reason = rows["class_total_reason"].iloc[0]
    assert (rows["class_total_reason"] == reason).all()
    assert "19,456" in reason and "11,646" in reason and "not explained" in reason
    assert "Caen" not in reason
    others = utpf[utpf["utpf_class"].isin([2, 3])]
    assert others["total_reconciles"].all() and others["class_total_reason"].isna().all()


@pytest.mark.requires_data
@needs_utpf
def test_bus_only_mirrors_the_printed_tcsp_icon_not_a_mode_census(utpf: pd.DataFrame) -> None:
    # p.30: Metz runs Mettis BHNS but prints no TCSP icon; p.24: Lens (BHNS only) prints one.
    nets = utpf.set_index("network")
    assert bool(nets.loc["Metz", "bus_only"]) and not bool(nets.loc["Lens", "bus_only"])


@pytest.mark.parametrize(("modes", "bus_only"), [("bus_only", True), ("tcsp", False)])
def test_load_utpf_bus_only_follows_the_icon_column_alone(
    tmp_path: Path, modes: str, bus_only: bool
) -> None:
    # bus_only mirrors the icon column; an unknown mode word is rejected, not guessed.
    out = load_utpf(_write(tmp_path, pd.DataFrame([_net(modes=modes)]), _xw()))
    assert bool(out.loc[0, "bus_only"]) is bus_only


def test_load_utpf_rejects_a_mode_word_that_is_not_an_icon_state(tmp_path: Path) -> None:
    with pytest.raises(UtpfError, match="unknown modes"):
        load_utpf(_write(tmp_path, pd.DataFrame([_net(modes="bhns")]), _xw()))


@pytest.mark.requires_data
@needs_utpf
def test_every_network_has_aom_or_reason(utpf: pd.DataFrame) -> None:
    has_siren = utpf["aom_siren"].notna()
    has_reason = utpf["aom_reason"].notna()
    assert (has_siren ^ has_reason).all(), utpf.loc[~(has_siren ^ has_reason), "network"].tolist()
    assert utpf.loc[has_siren, "aom_siren"].str.fullmatch(r"\d{9}").all()
    # An AOM holding several UTPF networks lists every sibling, so no per-AOM
    # figure can be built from one network alone (no double count, no split).
    matched = utpf[has_siren]
    dup = matched["aom_siren"].duplicated(keep=False)
    assert matched.loc[dup, "shared_aom_networks"].notna().all()
    assert matched.loc[~dup, "shared_aom_networks"].isna().all()
    for _, row in matched[dup].iterrows():
        same_aom = matched.loc[matched["aom_siren"].eq(row["aom_siren"]), "network"]
        assert set(row["shared_aom_networks"].split(" | ")) == set(same_aom) - {row["network"]}
    # Multi-town network whose towns resolve to different AOMs stays null with a reason.
    valence = utpf.set_index("network").loc["Valence / Romans"]
    assert pd.isna(valence["aom_siren"]) and "not split" in valence["aom_reason"]
    # Each of the 8 unmatched networks carries its researched reason, then the rule's evidence.
    unmatched = utpf[~has_siren].set_index("network")["aom_reason"]
    assert set(unmatched.index) == set(UNMATCHED_REASONS)
    for net, reason in unmatched.items():
        assert reason.startswith(UNMATCHED_REASONS[net] + " Exact-name rule: "), net
    xw = pd.read_csv(UTPF / "network_aom.csv", dtype=str, keep_default_na=False)
    assert list(xw.columns) == list(CROSSWALK_COLUMNS)
    assert sorted(xw["network"]) == sorted(utpf["network"])


@pytest.mark.requires_data
@needs_utpf
def test_modes_flag_bus_only(utpf: pd.DataFrame) -> None:
    # p.24: no TCSP icon for Perpignan, Toulon, Valence / Romans ("à TCSP (24 réseaux)").
    c1 = utpf[utpf["utpf_class"].eq(1)]
    assert set(c1.loc[c1["bus_only"], "network"]) == {"Perpignan", "Toulon", "Valence / Romans"}
    # p.30: "Total Classe 2 à TCSP (4 réseaux)".
    c2 = utpf[utpf["utpf_class"].eq(2) & utpf["in_class_total"]]
    assert set(c2.loc[~c2["bus_only"], "network"]) == {"Besançon", "Brest", "Mans (Le)", "Reims"}
    assert utpf.loc[utpf["utpf_class"].eq(3), "bus_only"].all()
    assert (utpf["bus_only"] == utpf["modes"].eq("bus_only")).all()


@pytest.mark.requires_data
@needs_utpf
def test_every_row_cites_its_page_and_missing_values_have_reasons(utpf: pd.DataFrame) -> None:
    assert utpf["page"].isin(["24-25", "28-29", "30-31", "36-37", "38-39", "40-41"]).all()
    values = ["population_k", "km_produced_k", "trips_k", "fleet", "revenue_k_eur", "opex_k_eur"]
    missing = utpf[values].isna().any(axis=1)
    assert utpf.loc[missing, "value_reason"].notna().all()
    assert utpf.loc[~missing, "value_reason"].isna().all()
    # Spot values read off the page by hand.
    lyon = utpf.set_index("network").loc["Lyon"]
    assert (lyon["trips_k"], lyon["km_produced_k"], lyon["opex_k_eur"]) == (
        428_826,
        59_391,
        479_289,
    )
    fos = utpf.set_index("network").loc["Fos-sur-Mer / Salon de Provence"]
    assert pd.isna(fos["fleet"]) and "printed 0 on an N.S. row" in fos["value_reason"]


# Read off the page images by hand on 2026-12-09, not from the extractor:
# (population_k, km_produced_k, trips_k, fleet, revenue_k_eur, opex_k_eur); None = printed "ns".
HAND_READ: dict[str, tuple[float | None, ...]] = {
    "Angers": (314, 11_916, 38_816, 363, 16_477, 70_650),  # p.24-25
    "Caen": (279, 12_520, 22_233, 247, 14_982, 68_792),
    "Valenciennes": (353, 9_343, 18_435, 294, 4_823, 61_514),
    "Berre (Etang de)": (348, 7_688, 5_397, 284, 3_215, 39_299),  # p.28-29
    "Cherbourg": (183, 4_648, 3_896, 111, 2_656, 18_246),
    "Evreux": (113, 1_839, 3_053, 59, 1_796, 9_923),
    "Nancy Suburbain": (267, 2_170, 1_615, 62, 1_994, 9_099),  # p.30-31
    "Troyes": (179, 3_314, 5_924, 105, 3_819, 23_527),
    "Alençon": (57, 917, 917, 38, 597, 4_369),  # p.36-37
    "Chaumont": (45, 821, 885, 41, 837, 4_422),
    "Lisieux": (None, 701, 460, 55, 124, 2_297),  # p.38-39
    "Menton": (74, 2_153, 1_902, None, None, None),
    "Monaco": (35, 1_364, 7_313, 50, 5_273, 13_948),
    "Saint Julien en Genevois": (40, 34, None, 13, 13, 207),  # p.40-41
    "Vierzon": (26, 346, 473, 15, 279, 2_163),
}


@pytest.mark.requires_data
@needs_utpf
@pytest.mark.parametrize("network", sorted(HAND_READ))
def test_rows_match_hand_read_pdf(utpf: pd.DataFrame, network: str) -> None:
    row = utpf.set_index("network").loc[network]
    got = tuple(None if pd.isna(row[c]) else float(row[c]) for c in VALUE_COLUMNS)
    assert got == HAND_READ[network]


@pytest.mark.requires_data
@needs_utpf
def test_source_json_records_provenance() -> None:
    src = json.loads((UTPF / "SOURCE.json").read_text())
    assert src["url"].startswith("https://proxy.otl-plugin.utpf-mobilites.fr/")
    assert re.fullmatch(r"[0-9a-f]{64}", src["sha256"])
    assert src["licence"] == "paid publication, open URL, cited"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", src["fetch_date"])
    assert any("p.23" in note and "2022" in note for note in src["known_issues"])
    assert not any("Caen" in note for note in src["known_issues"])


# --------------------------------------------------------------------------- synthetic


def _write(tmp: Path, nets: pd.DataFrame, xw: pd.DataFrame) -> Path:
    folder = tmp / "schemes" / "utpf"
    folder.mkdir(parents=True)
    xw = xw.assign(shared_aom_networks="")
    nets.to_csv(folder / "utpf_2023_networks.csv", index=False)
    xw.to_csv(folder / "network_aom.csv", index=False)
    return tmp


def _net(**over: str) -> dict[str, str]:
    row = dict.fromkeys(NETWORK_COLUMNS, "")
    row.update(
        network="A",
        utpf_class="3",
        population_k="10",
        km_produced_k="100",
        trips_k="50",
        fleet="5",
        revenue_k_eur="1",
        opex_k_eur="2",
        modes="bus_only",
        trips_from_ticketing="true",
        not_in_panel="false",
        in_class_total="true",
        page="36-37",
    )
    row.update(over)
    return row


def test_load_utpf_rejects_missing_value_without_reason(tmp_path: Path) -> None:
    nets = pd.DataFrame([_net(trips_k="")])
    xw = pd.DataFrame(
        [
            {
                "network": "A",
                "aom_siren": "200000001",
                "aom_name": "X",
                "match_method": "principal_commune",
                "aom_reason": "",
            }
        ]
    )
    with pytest.raises(UtpfError, match="without a reason"):
        load_utpf(_write(tmp_path, nets, xw))


def _xw(**over: str) -> pd.DataFrame:
    row = {
        "network": "A",
        "aom_siren": "200000001",
        "aom_name": "X",
        "match_method": "principal_commune",
        "aom_reason": "",
    }
    row.update(over)
    return pd.DataFrame([row])


@pytest.mark.parametrize("col", ["trips_from_ticketing", "not_in_panel", "in_class_total"])
@pytest.mark.parametrize("value", ["", "True", "yes"])
def test_load_utpf_rejects_flags_that_are_not_true_or_false(
    tmp_path: Path, col: str, value: str
) -> None:
    nets = pd.DataFrame([_net(**{col: value})])
    with pytest.raises(UtpfError, match=col):
        load_utpf(_write(tmp_path, nets, _xw()))


def test_load_utpf_requires_a_reason_naming_each_missing_field(tmp_path: Path) -> None:
    nets = pd.DataFrame([_net(population_k="", value_reason="trips_k: printed 'ns'")])
    with pytest.raises(UtpfError, match="population_k"):
        load_utpf(_write(tmp_path, nets, _xw()))


@pytest.mark.parametrize("value", ["ns", "1 234", "12,5"])
def test_load_utpf_rejects_a_non_numeric_value_cell_naming_it(tmp_path: Path, value: str) -> None:
    nets = pd.DataFrame([_net(trips_k=value)])
    with pytest.raises(UtpfError, match=r"trips_k.*'A'"):
        load_utpf(_write(tmp_path, nets, _xw()))


def test_load_utpf_rejects_blank_class(tmp_path: Path) -> None:
    with pytest.raises(UtpfError, match="utpf_class"):
        load_utpf(_write(tmp_path, pd.DataFrame([_net(utpf_class="")]), _xw()))


@pytest.mark.parametrize(
    ("siren", "reason", "match"),
    [("12345", "", "9 digits"), ("200000001", "no AOM", "both")],
)
def test_load_utpf_rejects_malformed_crosswalk(
    tmp_path: Path, siren: str, reason: str, match: str
) -> None:
    xw = _xw(aom_siren=siren, aom_reason=reason)
    with pytest.raises(UtpfError, match=match):
        load_utpf(_write(tmp_path, pd.DataFrame([_net()]), xw))


def test_class_reconciliation_flags_a_class_whose_rows_miss_the_printed_total() -> None:
    frame = pd.DataFrame(
        {
            "utpf_class": [1, 1, 2, 2, 2],
            "in_class_total": [True, True, True, True, False],
            "km_produced_k": [10.0, 20.0, 5.0, 6.0, 99.0],
            "trips_k": [100.0, 200.0, 50.0, 60.0, 999.0],
        }
    )
    totals = {
        1: (2, 30, 290, "24-25"),  # trips 10 over the print: more than rounding can explain
        2: (2, 12, 110, "30-31"),  # km 1 off: within rounding of 2 whole-thousand rows
    }
    out = class_reconciliation(frame, totals).set_index("utpf_class")
    assert not out.loc[1, "total_reconciles"]
    assert "trips 10" in out.loc[1, "class_total_reason"]
    assert "not explained" in out.loc[1, "class_total_reason"]
    assert out.loc[2, "total_reconciles"] and pd.isna(out.loc[2, "class_total_reason"])


def test_class_reconciliation_flags_a_count_mismatch() -> None:
    frame = pd.DataFrame(
        {"utpf_class": [3], "in_class_total": [True], "km_produced_k": [1.0], "trips_k": [1.0]}
    )
    out = class_reconciliation(frame, {3: (2, 1, 1, "40-41")})
    assert not out["total_reconciles"].iloc[0]
    assert "1 rows" in out["class_total_reason"].iloc[0]


def test_load_utpf_rejects_network_without_aom_or_reason(tmp_path: Path) -> None:
    nets = pd.DataFrame([_net()])
    xw = pd.DataFrame(
        [{"network": "A", "aom_siren": "", "aom_name": "", "match_method": "", "aom_reason": ""}]
    )
    with pytest.raises(UtpfError, match="without AOM or reason"):
        load_utpf(_write(tmp_path, nets, xw))


def test_load_utpf_keeps_unmatched_rows_with_null_values(tmp_path: Path) -> None:
    nets = pd.DataFrame(
        [_net(), _net(network="B", trips_k="", value_reason="trips_k: printed 'ns'")]
    )
    xw = pd.DataFrame(
        [
            {
                "network": "A",
                "aom_siren": "200000001",
                "aom_name": "X",
                "match_method": "m",
                "aom_reason": "",
            },
            {
                "network": "B",
                "aom_siren": "",
                "aom_name": "",
                "match_method": "m",
                "aom_reason": "no AOM",
            },
        ]
    )
    out = load_utpf(_write(tmp_path, nets, xw)).set_index("network")
    assert len(out) == 2
    assert pd.isna(out.loc["B", "trips_k"]) and out.loc["B", "trips_k"] is not None
    assert pd.isna(out.loc["B", "aom_siren"]) and out.loc["B", "aom_reason"] == "no AOM"


def _aom() -> tuple[pd.DataFrame, pd.DataFrame]:
    aom = pd.DataFrame(
        [
            ("200000001", "CA Alpha", "Alpha", "CA"),
            ("200000002", "CA Beta", "Beta", "CA"),
            ("200000003", "Région Gamma", "Alpha", "Région"),
            ("200000004", "CC Delta", "Delta", "CC"),
            ("200000005", "CC Delta Bis", "Delta", "CC"),
        ],
        columns=["aom_siren", "aom_name", "principal", "legal_form"],
    )
    members = pd.DataFrame(
        [
            ("Alpha", "200000001"),
            ("Epsilon", "200000001"),
            ("Beta", "200000002"),
        ],
        columns=["commune_name", "aom_siren"],
    )
    return aom, members


def test_crosswalk_matches_one_local_aom_and_ignores_regions() -> None:
    xw = build_crosswalk(["Alpha", "Epsilon"], *_aom()).set_index("network")
    assert xw.loc["Alpha", "aom_siren"] == "200000001"
    assert xw.loc["Alpha", "match_method"] == "principal_commune"
    assert xw.loc["Epsilon", "aom_siren"] == "200000001"
    assert xw.loc["Epsilon", "match_method"] == "member_commune"


def test_crosswalk_never_guesses_multi_or_unmatched() -> None:
    xw = build_crosswalk(["Alpha / Beta", "Delta", "Omega"], *_aom()).set_index("network")
    assert (xw["aom_siren"] == "").all()
    assert "different Cerema 2026 local AOMs" in xw.loc["Alpha / Beta", "aom_reason"]
    assert "ambiguous" in xw.loc["Delta", "aom_reason"]
    assert "matches no principal or member commune" in xw.loc["Omega", "aom_reason"]


def test_crosswalk_refuses_a_member_name_also_found_under_a_regional_aom() -> None:
    # "Zeta" is a member of local CA Alpha, and a homonym Zeta sits under Région Gamma,
    # which is excluded. The local match could be the wrong town: no SIREN, with a reason.
    aom, members = _aom()
    members = pd.concat(
        [
            members,
            pd.DataFrame(
                [("Zeta", "200000001"), ("Zeta", "200000003")],
                columns=["commune_name", "aom_siren"],
            ),
        ]
    )
    xw = build_crosswalk(["Zeta", "Alpha / Zeta"], aom, members).set_index("network")
    assert xw.loc["Zeta", "aom_siren"] == ""
    assert "homonym" in xw.loc["Zeta", "aom_reason"]
    # "Alpha" pins CA Alpha on its own, so the regional homonym of "Zeta" does not block it.
    assert xw.loc["Alpha / Zeta", "aom_siren"] == "200000001"


COG_HEADER = (
    '"MOD","DATE_EFF","TYPECOM_AV","COM_AV","TNCC_AV","NCC_AV","NCCENR_AV","LIBELLE_AV",'
    '"TYPECOM_AP","COM_AP","TNCC_AP","NCC_AP","NCCENR_AP","LIBELLE_AP"\n'
)


def _cog_row(mod: str, date: str, code: str, before: str, typ: str, after: str) -> str:
    return f'"{mod}","{date}","COM","{code}","0","","{before}","{before}","{typ}","{code}","0","","{after}","{after}"\n'  # noqa: E501


OCTEVILLE = "Cherbourg-Octeville"


def test_cog_current_names_follow_the_code_to_today(tmp_path: Path) -> None:
    # Cherbourg 50129 -> Cherbourg-Octeville (2000) -> Cherbourg-en-Cotentin (2016);
    # the 2016 COMD row (delegated commune) is not the current commune.
    path = tmp_path / "mvt.csv"
    path.write_text(
        COG_HEADER
        + _cog_row("32", "2016-01-01", "50129", OCTEVILLE, "COMD", OCTEVILLE)
        + _cog_row("32", "2016-01-01", "50129", OCTEVILLE, "COM", "Cherbourg-en-Cotentin")
        + _cog_row("31", "2000-02-28", "50129", "Cherbourg", "COM", OCTEVILLE)
        + _cog_row("10", "1999-12-29", "88413", "Saint-Dié", "COM", "Saint-Dié-des-Vosges"),
        encoding="utf-8",
    )
    names = cog_current_names(path)
    assert names[norm_name("Cherbourg")] == ("50129", "Cherbourg-en-Cotentin")
    assert names[norm_name("Saint-Dié")] == ("88413", "Saint-Dié-des-Vosges")


def test_cog_current_names_drop_a_name_held_by_two_codes(tmp_path: Path) -> None:
    path = tmp_path / "mvt.csv"
    path.write_text(
        COG_HEADER
        + _cog_row("10", "1990-01-01", "11111", "Omega", "COM", "Omega-Nord")
        + _cog_row("10", "1991-01-01", "22222", "Omega", "COM", "Omega-Sud"),
        encoding="utf-8",
    )
    assert norm_name("Omega") not in cog_current_names(path)


def test_cog_current_names_ignore_a_split_off_commune(tmp_path: Path) -> None:
    # MOD 21: Boismé was re-established out of Bressuire; Bressuire still exists.
    row = '"21","1990-01-01","COM","79049","0","","Bressuire","Bressuire","COM","79038","0","","Boismé","Boismé"\n'  # noqa: E501
    path = tmp_path / "mvt.csv"
    path.write_text(COG_HEADER + row, encoding="utf-8")
    assert norm_name("Bressuire") not in cog_current_names(path)


def test_cog_current_names_drop_a_name_that_is_still_a_commune(tmp_path: Path) -> None:
    path = tmp_path / "mvt.csv"
    path.write_text(
        COG_HEADER + _cog_row("31", "2019-01-01", "79185", "Moulins", "COM", "Saint-Amand"),
        encoding="utf-8",
    )
    assert norm_name("Moulins") in cog_current_names(path)
    assert norm_name("Moulins") not in cog_current_names(path, current={norm_name("Moulins")})


def test_crosswalk_from_cerema_requires_the_cog_file(tmp_path: Path) -> None:
    ods = tmp_path / "cerema_aom_2026" / "base-rt-2026.ods"
    with pytest.raises(FileNotFoundError, match="v_mvt_commune_2026.csv"):
        crosswalk_from_cerema(ods, ["Cherbourg"])


def test_crosswalk_matches_a_renamed_town_through_the_cog() -> None:
    aom, members = _aom()
    renamed = {norm_name("Old Alpha"): ("99999", "Alpha")}
    xw = build_crosswalk(["Old Alpha", "Omega"], aom, members, renamed).set_index("network")
    assert xw.loc["Old Alpha", "aom_siren"] == "200000001"
    assert xw.loc["Old Alpha", "match_method"] == "cog_rename+principal_commune"
    # A name the COG does not know is still unmatched, with the reason unchanged.
    assert "matches no principal or member commune" in xw.loc["Omega", "aom_reason"]


def test_crosswalk_flags_networks_sharing_one_aom() -> None:
    xw = build_crosswalk(["Alpha", "Epsilon", "Beta"], *_aom()).set_index("network")
    assert xw.loc["Alpha", "shared_aom_networks"] == "Epsilon"
    assert xw.loc["Epsilon", "shared_aom_networks"] == "Alpha"
    assert xw.loc["Beta", "shared_aom_networks"] == ""


def test_norm_name_moves_article_and_expands_sur() -> None:
    assert norm_name("Havre (Le)") == norm_name("Le Havre")
    assert norm_name("Isle d'Abeau (L')") == norm_name("L'Isle-d'Abeau")
    assert norm_name("Saint-Etienne") == norm_name("Saint-Étienne")
    assert norm_name("Chalon s/Saône") == norm_name("Chalon-sur-Saône")
    assert norm_name("Roche s/Yon (La)") == norm_name("La Roche-sur-Yon")
    assert norm_name("Voiron (Réunir Dauphiné)") == "voiron"
