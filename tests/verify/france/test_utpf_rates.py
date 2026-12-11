"""FR-04b rates: rate = UTPF 2023 boardings / UTPF 2023 vehicle-km produced.

The verifier reads the raw UTPF folder itself. Its own PAN feed map only sets scope
(the AOM must be linked); no GTFS window or deadhead share enters the rate.
"""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from aequitas.verify.france import feed_links, null_reasons, policy
from aequitas.verify.france.policy import load_utpf, utpf_calibration
from aequitas.verify.second import SecondEvidence
from tests.verify.france.test_feed_links import _gtfs, _refresh_log

NETWORKS = (
    "network,utpf_class,population_k,km_produced_k,trips_k,fleet,revenue_k_eur,opex_k_eur,"
    "modes,trips_from_ticketing,not_in_panel,in_class_total,page,value_reason\n"
    "Busville,2,100,500,1000,50,1000,5000,bus_only,true,false,true,28-29,\n"
    "Tramcity,1,300,3000,9000,200,9000,50000,tcsp,true,false,true,24-25,\n"
    "Nowhere,3,20,100,200,10,100,900,bus_only,false,false,true,36-37,\n"
    "Gapton,3,20,100,,10,100,900,bus_only,false,true,true,36-37,trips_k: printed N.S.\n"
    "Unlinked,2,80,400,1200,40,800,4000,bus_only,true,false,true,28-29,\n"
    "Biasburg,3,30,200,300,12,150,1000,bus_only,true,true,true,38-39,\n"
)
CROSSWALK = (
    "network,aom_siren,aom_name,match_method,aom_reason,shared_aom_networks\n"
    "Busville,200000001,AOM Busville,principal_commune,,\n"
    "Tramcity,200000002,AOM Tramcity,principal_commune,,\n"
    "Nowhere,,,,town matches no Cerema 2026 AOM,\n"
    "Gapton,200000004,AOM Gapton,principal_commune,,\n"
    "Unlinked,200000005,AOM Unlinked,principal_commune,,\n"
    "Biasburg,200000007,AOM Biasburg,principal_commune,,\n"
)
LINKED = {"200000001", "200000002", "200000004", "200000007"}


def _raw(root: Path, networks: str = NETWORKS, crosswalk: str = CROSSWALK) -> Path:
    folder = root / policy.UTPF_DIR
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "utpf_2023_networks.csv").write_text(networks, encoding="utf-8")
    (folder / "network_aom.csv").write_text(crosswalk, encoding="utf-8")
    return root


def _row(table: pd.DataFrame, siren: str) -> pd.Series:
    return table.set_index("aom_siren").loc[siren]


def _assert_depth(table: pd.DataFrame) -> None:
    for col in ("rate", "tcu_2016_rate"):
        null = table[col].isna()
        assert table.loc[null, f"{col}_reason"].notna().all()
        assert table.loc[~null, f"{col}_reason"].isna().all()


def test_loader_reads_raw_csv(tmp_path: Path) -> None:
    utpf = load_utpf(_raw(tmp_path))
    assert list(utpf["network"]) == [
        "Busville", "Tramcity", "Nowhere", "Gapton", "Unlinked", "Biasburg",
    ]
    busville = utpf.set_index("network").loc["Busville"]
    assert busville["aom_siren"] == "200000001"
    assert busville["bus_only"]
    assert busville["trips_k"] == 1000 and busville["km_produced_k"] == 500
    assert not utpf.set_index("network").loc["Tramcity", "bus_only"]
    assert pd.isna(utpf.set_index("network").loc["Nowhere", "aom_siren"])
    assert pd.isna(utpf.set_index("network").loc["Gapton", "trips_k"])


def test_loader_keeps_leading_zero_siren(tmp_path: Path) -> None:
    crosswalk = CROSSWALK.replace("200000001", "012345678")
    utpf = load_utpf(_raw(tmp_path, crosswalk=crosswalk))
    assert utpf.set_index("network").loc["Busville", "aom_siren"] == "012345678"


def test_loader_rejects_unknown_mode(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="modes"):
        load_utpf(_raw(tmp_path, networks=NETWORKS.replace("bus_only,true", "ferry,true", 1)))


def test_loader_rejects_duplicate_crosswalk_rows(tmp_path: Path) -> None:
    dup = CROSSWALK + "Busville,200000009,AOM X,principal_commune,,\n"
    with pytest.raises(ValueError, match="network_aom"):
        load_utpf(_raw(tmp_path, crosswalk=dup))


def test_rate_is_boardings_over_km_produced(tmp_path: Path) -> None:
    table = utpf_calibration(load_utpf(_raw(tmp_path)), LINKED)
    row = _row(table, "200000001")
    assert row["trips"] == 1_000_000
    assert row["km_produced"] == 500_000
    assert row["rate"] == pytest.approx(2.0)
    assert row["rate_source"] == "UTPF 2023"
    _assert_depth(table)


def test_no_gtfs_window_or_deadhead_columns() -> None:
    assert "scheduled_commercial_km" not in policy.CALIBRATION_COLUMNS
    assert "implied_deadhead_share" not in policy.CALIBRATION_COLUMNS


def test_unlinked_aom_is_null_with_link_reason(tmp_path: Path) -> None:
    utpf = load_utpf(_raw(tmp_path))
    plain = _row(utpf_calibration(utpf, LINKED), "200000005")
    assert pd.isna(plain["rate"])
    assert plain["rate_reason"] == null_reasons.UTPF_GTFS_UNMAPPED
    # Boardings and km are still shown: only the rate is out of scope.
    assert plain["trips"] == 1_200_000
    specific = utpf_calibration(
        utpf, LINKED, unmapped_reasons={"200000005": null_reasons.FEED_SHARED_OWNER}
    )
    assert _row(specific, "200000005")["rate_reason"] == null_reasons.FEED_SHARED_OWNER
    _assert_depth(specific)


def test_multimodal_missing_and_no_siren_stay_null(tmp_path: Path) -> None:
    table = utpf_calibration(load_utpf(_raw(tmp_path)), LINKED)
    tram = _row(table, "200000002")
    assert pd.isna(tram["rate"]) and pd.isna(tram["trips"])
    assert tram["rate_reason"] == null_reasons.UTPF_MULTIMODAL
    assert _row(table, "200000004")["rate_reason"] == null_reasons.UTPF_VALUE_MISSING
    nowhere = table.set_index("networks").loc["Nowhere"]
    assert nowhere["rate_reason"] == null_reasons.UTPF_NO_SIREN
    assert len(table) == 6
    _assert_depth(table)


def test_zero_km_produced_is_null(tmp_path: Path) -> None:
    networks = NETWORKS.replace("Busville,2,100,500,", "Busville,2,100,0,")
    row = _row(utpf_calibration(load_utpf(_raw(tmp_path, networks=networks)), LINKED), "200000001")
    assert pd.isna(row["rate"])
    assert row["rate_reason"] == null_reasons.UTPF_VALUE_MISSING


def test_shared_aom_sums_bus_only_networks(tmp_path: Path) -> None:
    crosswalk = CROSSWALK.replace("Unlinked,200000005", "Unlinked,200000001")
    table = utpf_calibration(load_utpf(_raw(tmp_path, crosswalk=crosswalk)), LINKED)
    row = _row(table, "200000001")
    assert row["networks"] == "Busville | Unlinked"
    assert row["rate"] == pytest.approx(2_200_000 / 900_000)


def test_tcu_2016_is_sensitivity_only(tmp_path: Path) -> None:
    tcu = {"200000001": (900_000.0, 600_000.0), "200000002": (8_000_000.0, 2_000_000.0)}
    table = utpf_calibration(load_utpf(_raw(tmp_path)), LINKED, tcu_2016=tcu)
    assert _row(table, "200000001")["tcu_2016_rate"] == pytest.approx(1.5)
    assert pd.isna(_row(table, "200000002")["rate"])
    assert _row(table, "200000002")["tcu_2016_rate"] == pytest.approx(4.0)
    _assert_depth(table)


def _dataset(did: str, owners: tuple[str, ...], sub_types: tuple[str, ...] = ("urban",)) -> dict:
    return {
        "id": did, "page_url": None, "type": "public-transit", "sub_types": list(sub_types),
        "legal_owners": [{"siren": s} for s in owners],
        "resources": [{"id": int(did[1:]), "format": "GTFS"}],
    }


def test_feed_map_scope_and_reasons() -> None:
    datasets = [
        _dataset("d1", ("200000001",)),
        _dataset("d2", ("200000005", "200000009")),
        _dataset("d3", ("200000006",), sub_types=("intercity",)),
        _dataset("d4", ("200000006",), sub_types=("intercity",)),
    ]
    linked, reasons = feed_links.aom_scope(datasets, {1, 2, 3, 4})
    assert linked == {"200000001"}
    assert reasons == {
        "200000005": null_reasons.FEED_SHARED_OWNER,
        "200000009": null_reasons.FEED_SHARED_OWNER,
        "200000006": null_reasons.FEED_NOT_URBAN,
    }


def test_prepare_registers_rates_and_counts(tmp_path: Path) -> None:
    _raw(tmp_path)
    datasets = tmp_path / feed_links.DATASETS
    datasets.parent.mkdir(parents=True)
    datasets.write_text(
        json.dumps([_dataset("d1", ("200000001",)), _dataset("d5", ("200000005",))]),
        encoding="utf-8",
    )
    _gtfs(tmp_path / "data/raw/france/nap_gtfs/1.zip")
    _refresh_log(tmp_path)
    feeds = [
        {"resource_id": 1, "path": "data/raw/france/nap_gtfs/1.zip"},
        {"resource_id": 5, "path": "data/raw/france/nap_gtfs/5.zip"},
    ]
    (tmp_path / feed_links.MANIFEST).write_text(json.dumps({"feeds": feeds}), encoding="utf-8")
    evidence = SecondEvidence()
    db = duckdb.connect()
    table = policy.utpf_rates(db, tmp_path, evidence)
    assert table is not None
    assert int(table["rate"].notna().sum()) == 1
    stored = db.execute("SELECT count(*) FROM verify_utpf_calibration WHERE rate IS NOT NULL")
    assert stored.fetchone() == (1,)
    assert any("1 of 5 AOMs with a rate" in note for note in evidence.notes)
    assert str(policy.UTPF_DIR / "utpf_2023_networks.csv") in evidence.inputs
    assert str(feed_links.MANIFEST) in evidence.inputs
    assert _row(table, "200000005")["rate_reason"] == null_reasons.feed_not_on_disk(["d5"])
    assert _row(table, "200000007")["rate_reason"] == null_reasons.UTPF_NOT_IN_PANEL


def test_prepare_without_raw_utpf_notes_and_continues(tmp_path: Path) -> None:
    evidence = SecondEvidence()
    assert policy.utpf_rates(duckdb.connect(), tmp_path, evidence) is None
    assert any("UTPF calibration unavailable" in note for note in evidence.notes)


def test_loader_reads_not_in_panel(tmp_path: Path) -> None:
    utpf = load_utpf(_raw(tmp_path)).set_index("network")
    assert utpf.loc["Biasburg", "not_in_panel"]
    assert not utpf.loc["Busville", "not_in_panel"]


def test_loader_rejects_bad_not_in_panel(tmp_path: Path) -> None:
    networks = NETWORKS.replace("bus_only,true,true,true,38-39", "bus_only,true,yes,true,38-39")
    with pytest.raises(ValueError, match="not_in_panel"):
        load_utpf(_raw(tmp_path, networks=networks))


def test_not_in_panel_network_is_null_with_reason(tmp_path: Path) -> None:
    table = utpf_calibration(load_utpf(_raw(tmp_path)), LINKED)
    row = _row(table, "200000007")
    assert pd.isna(row["rate"])
    assert row["rate_reason"] == null_reasons.UTPF_NOT_IN_PANEL
    # Printed boardings and km stay visible; only the rate is withheld.
    assert row["trips"] == 300_000 and row["km_produced"] == 200_000
    _assert_depth(table)


def test_not_in_panel_network_nulls_its_shared_aom(tmp_path: Path) -> None:
    crosswalk = CROSSWALK.replace("Biasburg,200000007", "Biasburg,200000001")
    table = utpf_calibration(load_utpf(_raw(tmp_path, crosswalk=crosswalk)), LINKED)
    row = _row(table, "200000001")
    assert row["networks"] == "Biasburg | Busville"
    assert row["rate_reason"] == null_reasons.UTPF_NOT_IN_PANEL
