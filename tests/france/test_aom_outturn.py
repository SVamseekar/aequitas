import csv
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

import pandas as pd
import pytest

from aequitas.france.schemes import OUTTURN_SCOPE, read_outturn
from scripts.fr_aom_outturn import (
    LINK_FIELDS,
    NAP_API,
    NETWORK_SCOPE,
    OUTTURN_FIELDS,
    TCU_BUS_SCOPE,
    TCU_DATA,
    TCU_NETWORK_SCOPE,
    feed_links,
    latest_outturn,
    load_datasets,
    numbers,
    route_inventory,
    tcu_outturn,
    write_csv,
)


def test_tcu_joins_the_official_lookups_and_keeps_latest_complete_pair(tmp_path: Path) -> None:
    lookups = tmp_path / "tcu"
    lookups.mkdir()
    (lookups / "tcu-enquete.csv").write_text("enq_id;enq_nomcourt\n33;TCU 2016\n42;TCU 2017\n")
    (lookups / "tcu-persmorale.csv").write_text(
        "pm_id;res_id;perstype_id;pm_datedebut;pm_datefin\n"
        "1;11;2;42005;\n2;12;2;42005;\n3;13;2;42005;\n"
        "4;14;2;42005;\n5;15;1;42005;\n6;16;2;43099;\n7;17;2;42005;\n8;18;2;42005;\n9;19;2;42005;\n"
    )
    (lookups / "tcu-reseau.csv").write_text(
        "res_id;res_nom;res_insee_com_pricipale;res_datedebut;res_datefin;res_fusion_id\n"
        "11;Legacy;1010;2010-01-01;2016-12-31;21\n"
        "12;Mixed;01020;2010-01-01;;\n"
        "13;Shares AOM;01030;2010-01-01;;\n"
        "14;Second network;01040;2010-01-01;;\n"
        "15;Authority record;01050;2010-01-01;;\n"
        "16;Late operator;01060;2010-01-01;;\n"
        "17;Missing split;01070;2010-01-01;;\n"
        "18;No TAD or PMR;01080;2010-01-01;;\n"
        "19;School service;01090;2010-01-01;;\n"
    )
    (tmp_path / "open-data-tcu-variables.csv").write_text(
        "var_id;var_unite\n504;milliers de voyages\n5875;km\n5878;km\n2201;km\n"
        "5688;milliers de voyages\n5689;milliers de voyages\n5274;\n5275;\n5276;\n5733;\n"
    )
    (tmp_path / "open-data-tcu-dataenq.csv").write_text(
        "enq_id;pm_id;var_id;dat_valeur;dat_date\n"
        + "".join(
            f"33;{pm};{var};{amount};12/06/2019\n"
            for pm in range(1, 10)
            for var, amount in (
                (504, "12,5"),
                (5875, 6000),
                (5878, 6000),
                (2201, 7000 if pm == 2 else 6000),
            )
        )
        + "33;1;5688;3;12/06/2019\n33;1;5689;0,5;12/06/2019\n"
        "33;7;5274;1;12/06/2019\n33;7;5275;0;12/06/2019\n"
        "33;8;5274;0;12/06/2019\n33;8;5275;0;12/06/2019\n"
        "33;9;5274;0;12/06/2019\n33;9;5275;0;12/06/2019\n"
        "33;9;5276;1;12/06/2019\n33;9;5733;1;12/06/2019\n"
        "42;1;2201;6400;12/06/2019\n42;1;2201;6600;12/06/2019\n"
    )
    communes = pd.DataFrame(
        {
            "com": [f"010{n}0" for n in range(1, 10)],
            "aom_id": [
                "123456789",
                "987654321",
                "345678901",
                "345678901",
                "456789012",
                "567890123",
                "111111111",
                "222222222",
                "333333333",
            ],
        }
    )
    bus, mixed, missing, absent, school, shared = tcu_outturn(tmp_path, communes)
    # Two networks map to one AOM: their scopes may overlap, so the AOM keeps a
    # withheld TCU row with the reason instead of reading as "not reported".
    assert shared["aom"] == "345678901" and shared["year"] == 2016
    assert shared["voyages"] is None and shared["veh_km"] is None
    assert "2 Cerema TCU 2016 operator pairs" in shared["outturn_reason"]
    assert "res_id=13" in shared["page"] and "res_id=14" in shared["page"]
    assert all(not row["outturn_reason"] for row in (bus, mixed, missing, absent, school))
    assert bus["aom"] == "123456789" and bus["year"] == 2016
    assert bus["voyages"] == 9_000 and bus["veh_km"] == 6000
    assert bus["scope"] == TCU_BUS_SCOPE and "fusion successor=21" in bus["page"]
    assert mixed["scope"] == TCU_NETWORK_SCOPE and mixed["veh_km"] == 7000
    assert "TAD" in bus["method"] and "PMR" in bus["method"]
    assert missing["scope"] == TCU_NETWORK_SCOPE and "TAD" in missing["scope_reason"]
    assert absent["scope"] == TCU_BUS_SCOPE and absent["voyages"] == 12_500
    assert school["scope"] == TCU_NETWORK_SCOPE and "school" in school["scope_reason"]
    fresh = dict(bus, year=2025, voyages=15_000, scope=NETWORK_SCOPE, source_file="report.pdf")
    # The newest AOM report row is central; the TCU row stays beside it as sensitivity.
    assert latest_outturn([bus, mixed, fresh]) == [bus, fresh, mixed]


def test_latest_outturn_keeps_newest_tcu_and_newest_report_per_aom() -> None:
    def row(year: int, source: str) -> dict:
        return {"aom": "123456789", "year": year, "source_file": source}

    tcu16, tcu17 = row(2016, TCU_DATA), row(2017, TCU_DATA)
    old, new = row(2023, "aom_reports/a.pdf"), row(2025, "aom_reports/b.pdf")
    assert latest_outturn([new, tcu17, old, tcu16]) == [tcu17, new]
    with pytest.raises(ValueError, match="same AOM and year"):
        latest_outturn([old, dict(old)])
    # A newer withheld TCU row never hides an older TCU pair with values.
    tcu16 |= {"voyages": 1.0, "outturn_reason": ""}
    tcu17 |= {"voyages": None, "outturn_reason": "Shared AOM."}
    assert latest_outturn([tcu17, tcu16, new]) == [tcu16, new]
    assert latest_outturn([tcu17, new]) == [tcu17, new]


def _dataset(
    ident: str, owners: list[str], resources: list[tuple[int, str]], sub_types: list[str]
) -> dict:
    return {
        "id": ident,
        "title": f"Réseau {ident}",
        "type": "public-transit",
        "sub_types": sub_types,
        "page_url": f"https://transport.data.gouv.fr/datasets/{ident}",
        "legal_owners": [{"siren": siren, "type": "aom"} for siren in owners],
        "resources": [{"id": rid, "format": fmt} for rid, fmt in resources],
    }


def test_feed_links_use_only_sole_owner_urban_datasets_and_give_reasons() -> None:
    aoms = {
        "111111111": "Linked",
        "222222222": "Aggregate only",
        "333333333": "No dataset",
        "444444444": "Feed not selected",
        "555555555": "School only",
    }
    datasets = [
        _dataset("own", ["111111111"], [(10, "GTFS"), (11, "gtfs-rt"), (12, "GTFS")], ["urban"]),
        _dataset("agg", ["111111111", "222222222", None], [(20, "GTFS")], ["urban"]),
        _dataset("late", ["444444444"], [(40, "GTFS")], ["urban"]),
        _dataset("school", ["555555555"], [(50, "GTFS")], ["school"]),
        # A name or place match alone never links: this dataset has no owner SIREN.
        _dataset("No dataset town", [], [(30, "GTFS")], ["urban"]),
    ]
    provenance = {"api_url": "https://api", "api_sha256": "ab" * 32, "fetched_at": "2026-12-09"}
    rows = feed_links(datasets, aoms, {"10", "11", "20", "30", "50"}, provenance)
    linked = [r for r in rows if r["status"] == "linked"]
    assert [(r["aom_id"], r["feed"]) for r in linked] == [("111111111", "10")]
    assert linked[0]["source_url"] == "https://transport.data.gouv.fr/datasets/own"
    assert linked[0]["api_sha256"] == "ab" * 32 and not linked[0]["reason"]
    reasons = {r["aom_id"]: r["reason"] for r in rows if r["status"] == "unlinked"}
    assert set(reasons) == {"222222222", "333333333", "444444444", "555555555"}
    assert "aggregate" in reasons["222222222"] and "agg" in reasons["222222222"]
    assert "No transport.data.gouv.fr dataset" in reasons["333333333"]
    assert "333333333" in reasons["333333333"] and "https://api" in reasons["333333333"]
    assert "40" in reasons["444444444"] and "not in the selected" in reasons["444444444"]
    assert "school" in reasons["555555555"]
    assert all(set(r) == set(LINK_FIELDS) for r in rows)


def test_unlinked_reason_cites_the_feed_selection_and_nap_validity() -> None:
    # Montargis shape (dataset 83326): sole owner and urban, but the shared
    # calendar selection drops the feed, so no supply backs a link.
    dataset = _dataset("amelys", ["444444444"], [(40, "GTFS")], ["urban"])
    dataset["resources"][0]["metadata"] = {"start_date": "2026-07-06", "end_date": "2026-12-20"}
    excluded = {"40": "inactive_on_shared_reference_weekday (2026-12-08)"}
    (row,) = feed_links([dataset], {"444444444": "Montargis"}, set(), {}, excluded)
    assert row["status"] == "unlinked"
    assert "inactive_on_shared_reference_weekday (2026-12-08)" in row["reason"]
    assert "2026-07-06 to 2026-12-20" in row["reason"]


def test_load_datasets_records_file_provenance(tmp_path: Path) -> None:
    path = tmp_path / "datasets_20261210.json"
    path.write_text(json.dumps([_dataset("own", ["111111111"], [(10, "GTFS")], ["urban"])]))
    datasets, provenance = load_datasets(path)
    assert datasets[0]["id"] == "own"
    assert provenance["api_url"] == NAP_API
    assert provenance["api_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert provenance["fetched_at"].endswith("Z")


def test_feed_links_reject_a_feed_owned_by_two_aoms() -> None:
    datasets = [
        _dataset("a", ["111111111"], [(10, "GTFS")], ["urban"]),
        _dataset("b", ["222222222"], [(10, "GTFS")], ["urban"]),
    ]
    with pytest.raises(ValueError, match="two AOMs"):
        feed_links(datasets, {"111111111": "A", "222222222": "B"}, {"10"}, {})


def test_route_inventory_scopes_every_bus_route_of_a_linked_feed(tmp_path: Path) -> None:
    with ZipFile(tmp_path / "500.zip", "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type,route_short_name\n1,3,1\n2,3,N\nt,0,T\n")
        feed.writestr("trips.txt", "route_id,service_id,trip_id\n1,s,a\n2,s,b\nt,s,c\n")
        feed.writestr("calendar_dates.txt", "service_id,date,exception_type\ns,20261208,1\n")
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,48.0,2.0\n")
        feed.writestr(
            "stop_times.txt", "trip_id,stop_id,departure_time\na,x,08:00:00\nb,x,08:00:00\n"
            "c,x,08:00:00\n",
        )
    links = {"500": ("111111111", "NAP dataset https://x legal owner SIREN 111111111")}
    rows = route_inventory(tmp_path, links)
    assert [(r["route_id"], r["aom_id"], r["scope"]) for r in rows] == [
        ("1", "111111111", OUTTURN_SCOPE),
        ("2", "111111111", OUTTURN_SCOPE),
    ]
    assert all(r["source"].startswith("NAP dataset https://x") and r["feed_sha256"] for r in rows)
    with pytest.raises(ValueError, match="route rule"):
        route_inventory(tmp_path, {"81678": ("111111111", "x")} | links)


def test_route_inventory_enumerates_only_bus_routes_with_trips(tmp_path: Path) -> None:
    with ZipFile(tmp_path / "81678.zip", "w") as feed:
        feed.writestr(
            "routes.txt",
            "route_id,route_type,route_short_name\nr,3,L1\nschool,3,School\nu,3,119\nunused,3,12\ntram,0,T1\n",
        )
        feed.writestr(
            "trips.txt", "route_id,service_id,trip_id\nr,s,a\nschool,s,b\nu,s,c\ntram,s,d\n"
        )
        feed.writestr("calendar_dates.txt", "service_id,date,exception_type\ns,20261208,1\n")
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,43.60,1.44\n")
        feed.writestr(
            "stop_times.txt", "trip_id,stop_id,departure_time\n"
            + "".join(f"{trip},x,08:00:00\n" for trip in "abcd"),
        )
    rows = route_inventory(tmp_path)
    assert [r["route_id"] for r in rows] == ["r", "school", "u"]
    assert rows[0]["aom_id"] == "253100986"
    assert all(r["scope"] == "unscoped" and r["scope_reason"] for r in rows[1:])


def test_route_inventory_excludes_carpool_routes_by_the_shared_rule(tmp_path: Path) -> None:
    # Grand Reims shape (PAN 83634): carpool lines published as bus route_type 3 (FR-07d).
    with ZipFile(tmp_path / "81678.zip", "w") as feed:
        feed.writestr(
            "agency.txt",
            "agency_id,agency_name\nBUS,Tisséo\nECOV,Grand Reims Mobilités Covoit\n",
        )
        feed.writestr(
            "routes.txt",
            "route_id,agency_id,route_type,route_short_name,route_desc\n"
            "r,BUS,3,L1,\nc,ECOV,3,Nord,\nd,BUS,3,Sud,Ligne de covoiturage sans réservation.\n",
        )
        feed.writestr("trips.txt", "route_id,service_id,trip_id\nr,s,a\nc,s,b\nd,s,c\n")
        feed.writestr("calendar_dates.txt", "service_id,date,exception_type\ns,20261208,1\n")
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,43.60,1.44\n")
        feed.writestr(
            "stop_times.txt", "trip_id,stop_id,departure_time\n"
            + "".join(f"{trip},x,08:00:00\n" for trip in "abc"),
        )
    rows = route_inventory(tmp_path)
    assert [r["route_id"] for r in rows] == ["r"]


def test_outturn_csv_preserves_comma_bearing_provenance_and_rejects_shifted_fields(
    tmp_path: Path,
) -> None:
    locator = 'network="Test, sample"; vars=504,2201,5875,5878'
    row = dict(
        zip(
            OUTTURN_FIELDS,
            (
                "123456789",
                2016,
                200,
                100,
                "tcu.csv",
                locator,
                TCU_BUS_SCOPE,
                "TCU operator CSV and Cerema commune register",
                "",
                "",
            ),
            strict=True,
        )
    )
    path = tmp_path / "aom_outturn.csv"
    write_csv(path, OUTTURN_FIELDS, [row])
    with path.open(newline="", encoding="utf-8") as source:
        (record,) = csv.DictReader(source, strict=True)
    assert set(record) == set(OUTTURN_FIELDS)
    assert record["page"] == locator and record["scope"] == TCU_BUS_SCOPE
    assert record["method"] == row["method"]

    header = ",".join(OUTTURN_FIELDS)
    path.write_text(
        f"{header}\n123456789,2016,200,100,tcu.csv,vars=504,2201,5875,5878,{TCU_BUS_SCOPE},{row['method']}\n"
    )
    with pytest.raises(ValueError, match="malformed outturn CSV"):
        read_outturn(tmp_path, tmp_path)


def test_report_numbers_handle_french_groups_and_fail_on_source_drift() -> None:
    assert numbers(r"Bus ([\d\u202f]+) km", "Bus 3\u202f920\u202f288 km") == (3_920_288,)
    with pytest.raises(ValueError, match="Official report text"):
        numbers(r"Bus (\d+) km", "missing")
