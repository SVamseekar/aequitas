import csv
from pathlib import Path
from zipfile import ZipFile

import pandas as pd
import pytest

from aequitas.france.schemes import read_outturn
from scripts.fr_aom_outturn import (
    NETWORK_SCOPE,
    OUTTURN_FIELDS,
    TCU_BUS_SCOPE,
    TCU_NETWORK_SCOPE,
    latest_outturn,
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
            "com": ["01010", "01020", "01030", "01040", "01050", "01060", "01070", "01080", "01090"],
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
    bus, mixed, missing, absent, school = tcu_outturn(tmp_path, communes)
    assert bus["aom"] == "123456789" and bus["year"] == 2016
    assert bus["voyages"] == 9_000 and bus["veh_km"] == 6000
    assert bus["scope"] == TCU_BUS_SCOPE and "fusion successor=21" in bus["page"]
    assert mixed["scope"] == TCU_NETWORK_SCOPE and mixed["veh_km"] == 7000
    assert "TAD" in bus["method"] and "PMR" in bus["method"]
    assert missing["scope"] == TCU_NETWORK_SCOPE and "TAD" in missing["scope_reason"]
    assert absent["scope"] == TCU_BUS_SCOPE and absent["voyages"] == 12_500
    assert school["scope"] == TCU_NETWORK_SCOPE and "school" in school["scope_reason"]
    fresh = dict(bus, year=2025, voyages=15_000, scope=NETWORK_SCOPE)
    assert latest_outturn([bus, mixed, fresh]) == [fresh, mixed]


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
