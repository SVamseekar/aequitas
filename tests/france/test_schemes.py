import hashlib
import json
from math import radians
from pathlib import Path
from zipfile import ZipFile

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import shapely
from conftest import pin_iris_polygons

from aequitas.analytics.appraisal import parameters
from aequitas.france.schemes import (
    BUS_DEADHEAD_SCOPE,
    LINKS_CSV,
    OUTTURN_SCOPE,
    SCHEME_METADATA,
    IrisLocator,
    appraisal_method_sha256,
    build,
    calibrate_outturn,
    frequency_screen,
    read_feed,
    read_network_links,
    sample_week,
    section_rows,
)


@pytest.mark.parametrize(
    ("stop_lats", "anchors", "shape", "arrival", "km", "source"),
    [
        ([48.0, 48.01], "", [], "08:03:00", 6371 * radians(0.01), "straight_line"),
        ([48.001, 48.009], "", [(48.0, 2), (48.01, 2)], "08:03:00",
         6371 * radians(0.008), "shape"),
        ([48.0014, 48.0086], "100,900", [(48.0, 2), (48.01, 2)], "08:03:00",
         6371 * radians(0.008), "shape"),
        ([48.0, 48.01], "", [(48.0, 2), (48.003, 2.002), (48.01, 2)], "08:00:27",
         6371 * radians(0.01), "straight_line"),
    ],
    ids=["stop-sequence-radius", "projected-termini", "anchored-termini", "scheduled-speed"],
)
def test_trip_length_uses_network_rule(
    tmp_path: Path, stop_lats: list[float], anchors: str, shape: list[tuple[float, float]],
    arrival: str, km: float, source: str,
) -> None:
    archive = tmp_path / "a7.zip"
    first_anchor, last_anchor = anchors.split(",") if anchors else ("", "")
    with ZipFile(archive, "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type\nr,3\n")
        feed.writestr("trips.txt", "trip_id,route_id,service_id,shape_id\nt,r,w,s\n")
        feed.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20261208,1\n")
        feed.writestr(
            "stops.txt", f"stop_id,stop_lat,stop_lon\na,{stop_lats[0]},2\nb,{stop_lats[1]},2\n",
        )
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_id,stop_sequence,arrival_time,departure_time,shape_dist_traveled\n"
            f"t,a,1,08:00:00,08:00:00,{first_anchor}\n"
            f"t,b,2,{arrival},08:04:00,{last_anchor}\n",
        )
        if shape:
            feed.writestr(
                "shapes.txt",
                "shape_id,shape_pt_sequence,shape_pt_lat,shape_pt_lon,shape_dist_traveled\n"
                + "".join(
                    f"s,{i},{lat},{lon},{i * 1000 / (len(shape) - 1)}\n"
                    for i, (lat, lon) in enumerate(shape)
                ),
            )
    trips, _ = read_feed(archive, sample_week("2026-12-08"), reference_day=1)
    assert trips.at[0, "length_km"] == pytest.approx(km, rel=0, abs=1e-8)
    assert trips.at[0, "length_source"] == source


def test_trip_without_stop_times_is_not_a_run(tmp_path: Path) -> None:
    # DECISIONS 2026-12-12 (FR-10 d2): a trip with a shape but no stop_times calls
    # nowhere, so it adds no run, km or untraced share.
    archive = tmp_path / "empty-trip.zip"
    with ZipFile(archive, "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type\nr,3\n")
        feed.writestr("trips.txt", "trip_id,route_id,service_id,shape_id\nt,r,w,s\nghost,r,w,s\n")
        feed.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20261208,1\n")
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\na,48.0,2\nb,48.01,2\n")
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
            "t,a,1,08:00:00,08:00:00\nt,b,2,08:04:00,08:04:00\n",
        )
        feed.writestr(
            "shapes.txt",
            "shape_id,shape_pt_sequence,shape_pt_lat,shape_pt_lon\ns,1,48.0,2\ns,2,48.01,2\n",
        )
    trips, _ = read_feed(archive, sample_week("2026-12-08"), reference_day=1)
    assert trips["trip_id"].tolist() == ["t"]
    assert trips.attrs["repair_audit"]["trips_without_stop_times"] == {"trips.txt": 1}
    assert trips["length_km"].notna().all()


def test_trip_length_skips_unlocated_middle_stop(tmp_path: Path) -> None:
    from aequitas.france import network

    archive = tmp_path / "a7.zip"
    with ZipFile(archive, "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type\nr,3\n")
        feed.writestr("trips.txt", "trip_id,route_id,service_id,shape_id\nt,r,w,s\n")
        feed.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20261208,1\n")
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\na,48,2\nb,,\nc,48.01,2\n")
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_id,stop_sequence,departure_time\n"
            "t,a,1,08:00:00\nt,b,2,08:01:00\nt,c,3,08:03:00\n",
        )
        feed.writestr(
            "shapes.txt",
            "shape_id,shape_pt_sequence,shape_pt_lat,shape_pt_lon\ns,1,48,2\ns,2,48.01,2\n",
        )

    dates = {"weekday": "2026-12-08", "saturday": None, "sunday": None}
    scan = network._scan_feed(archive, dates, use_arrow=False, repair=True)
    assert scan["trips"]["shape_rejection_reason"].item() == "missing_stop_coordinates"
    routes = network.build_route_tables({archive.stem: scan}, None).route_geometries
    assert routes["length_source"].item() == "stop_sequence"
    network_km = routes["length_km"].item()
    assert network_km == pytest.approx(1.111949266445, rel=0, abs=1e-12)

    representative = pd.DataFrame(
        {"length_km": [4.0], "length_source": ["route_shapes"]}, index=["r"],
    )
    trips, _ = read_feed(
        archive, sample_week(dates["weekday"]), reference_day=1, route_lengths=representative,
    )
    assert trips["length_km"].item() == network_km
    assert trips["length_source"].item() == "straight_line"


def test_calendar_and_geometry_preserve_missing_and_expand_frequencies(tmp_path: Path) -> None:
    path = tmp_path / "sample.zip"
    with ZipFile(path, "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type,route_desc\nr,3,BHNS\nrail,2,\n")
        feed.writestr(
            "trips.txt",
            "route_id,service_id,trip_id,shape_id\nr,s,a,trace\nr,s,b,\nr,s,c,\nrail,s,d,\n",
        )
        feed.writestr(
            "calendar_dates.txt",
            "service_id,date,exception_type\ns,20261202,1\ns,20261203,2\n",
        )
        feed.writestr(
            "frequencies.txt",
            "trip_id,start_time,end_time,headway_secs\na,06:00:00,07:00:00,1200\n",
        )
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,48,2\ny,48.01,2\nz,,\n")
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_sequence,stop_id,departure_time\n"
            "a,2,y,06:10:00\na,1,x,06:00:00\nb,1,x,07:00:00\nb,2,y,07:10:00\n"
            "c,1,x,08:00:00\nc,2,z,08:10:00\nd,1,x,09:00:00\nd,2,y,09:10:00\n",
        )
        feed.writestr(
            "shapes.txt",
            "shape_id,shape_pt_sequence,shape_pt_lat,shape_pt_lon\ntrace,2,48.01,2\ntrace,1,48,2\n",
        )
    trips, stops = read_feed(path, sample_week("2026-12-02"))
    assert stops.index.tolist() == ["x", "y", "z"]
    assert trips["trip_id"].tolist() == ["a", "b", "c"]
    assert trips["days"].tolist() == [4, 4, 4]
    assert trips["length_source"].iloc[:2].tolist() == ["shape", "straight_line"]
    assert pd.isna(trips["length_source"].iloc[2])
    assert trips["length_km"].iloc[:2].tolist() == pytest.approx([1.112, 1.112], abs=0.001)
    assert pd.isna(trips["length_km"].iloc[2])
    assert trips["shifts"].tolist() == [[0, 1200, 2400], [0], [0]]
    multimodal, _ = read_feed(path, sample_week("2026-12-02"), mode="all")
    assert multimodal.set_index("trip_id")["route_type"].to_dict() == {
        "a": 3, "b": 3, "c": 3, "d": 2,
    }
    assert multimodal["cost_mode"].tolist() == ["bhns"] * 3 + ["GTFS route type 2"]


def test_calibration_conserves_totals_and_rejects_unmatched_coverage() -> None:
    supply = pd.DataFrame(
        {
            "aom_id": ["a", "a", "a", "b", "c"],
            "iris_code": ["1", "2", None, "2", "3"],
            "scheduled_km": [40.0, 50.0, 10.0, 10.0, 25.0],
        }
    )
    outturn = pd.DataFrame(
        {
            "aom_id": ["a", "b", "d"],
            "vehicle_km": [110.0, 100.0, 10.0],
            "boardings": [220.0, 100.0, 0.0],
        }
    )
    calibrated, report = calibrate_outturn(supply, outturn)
    assert calibrated["calibrated_km"].iloc[:3].tolist() == pytest.approx([44, 55, 11])
    assert calibrated["baseline_boardings"].iloc[:3].tolist() == pytest.approx([88, 110, 22])
    # b: commercial scope, no uncited coverage band (FR-05c); c: no outturn row.
    assert calibrated["baseline_boardings"].iloc[3] == pytest.approx(100)
    assert pd.isna(calibrated["baseline_boardings"].iloc[4])
    assert report.set_index("aom_id").loc["a", "coverage_ratio"] == pytest.approx(100 / 110)
    assert pd.isna(report.set_index("aom_id").loc["d", "scheduled_km"])


def test_frequency_screen_keeps_components_and_evidence_gates_distinct() -> None:
    scoped = pd.DataFrame(
        {
            "region": ["ile-de-france", "bretagne"],
            "headway_min": [30.0, 35.0],
            "scheduled_km": [100.0, 200.0],
            "baseline_boardings": [200.0, 400.0],
            "random_arrivals_supported": [True, False],
        }
    )
    result = frequency_screen(scoped, 20, 2027)
    assert result["added_bus_km"] == pytest.approx(187.5)
    assert result["additional_trips"] == pytest.approx(142.5)
    assert result["annual_time_benefit_eur"] is None
    assert result["opex_low_eur"] < result["opex_high_eur"]
    assert result["annual_operating_cost_eur"] is None
    assert result["net_tonnes_saved"] is None
    from aequitas.analytics.appraisal import Evidence, FranceBusEmissionFactor

    bus_factor = FranceBusEmissionFactor(
        kg_co2e_per_vehicle_km=1.2, source_title="Fixture fleet",
        url="https://example.test/bus", table_page="Fuel consumption and factor",
    )
    uncited = frequency_screen(scoped, 20, 2027, bus_factor=bus_factor, avoided_car_km=100.0)
    assert uncited["avoided_car_km"] is None
    car_evidence = Evidence(
        source_title="Fixture", url="https://example.test/car", table_page="Fixture"
    )
    supported = frequency_screen(
        scoped.assign(random_arrivals_supported=True),
        20,
        2027,
        bus_factor=bus_factor,
        avoided_car_km=100.0,
        avoided_car_evidence=car_evidence,
    )
    assert supported["annual_time_benefit_eur"] > 0
    assert supported["gross_bus_tonnes"] == pytest.approx(0.225)
    assert supported["net_tonnes_saved"] == pytest.approx((100 * (0.0532 + 0.161) - 225) / 1000)
    assert supported["annual_carbon_benefit_eur"] == pytest.approx(
        supported["net_tonnes_saved"] * 256 * 1.032 ** 2 * 112.01 / 117.47
    )
    incomplete = frequency_screen(
        scoped.assign(untraced_run_share=[0, 0.1]), 20, 2027, bus_factor=bus_factor,
        avoided_car_km=100.0, avoided_car_evidence=car_evidence,
    )
    assert incomplete["covered_gross_bus_tonnes"] == pytest.approx(0.225)
    assert incomplete["gross_bus_tonnes"] is incomplete["net_tonnes_saved"] is None
    assert incomplete["unavailable"]["gross_bus_tonnes"]
    assert incomplete["added_bus_km"] is None and incomplete["unavailable"]["added_bus_km"]


def test_section_rows_do_not_rank_benchmarks_or_treat_new_service_as_existing() -> None:
    areas = pd.DataFrame(
        {
            "fedi_decile": [1],
            "evening_isolated": [True],
            "population": [50],
            "elderly_share": [0.2],
            "urban_rural": ["rural"],
            "region": ["bretagne"],
            "headway_min": [30.0],
            "scheduled_km": [100.0],
            "baseline_boardings": [None],
        }
    )
    rows = section_rows(areas, 2027)
    national = {
        row["section_id"]: row
        for row in rows
        if row["region"] == "all" and row["urban_rural"] == "all"
    }
    assert set(national) == {"a7", "j1", "j2", "j3", "ps1", "ps2", "ps3", "ps4", "ps5"}
    assert national["j2"]["value"] is None
    assert national["ps2"]["value"] is None and "19:00" in national["ps2"]["reason"]
    benchmark = json.loads(national["ps3"]["stats_json"])
    assert benchmark["benchmark_low"] is None and benchmark["benchmark_high"] is None
    assert benchmark["benchmark"]["published_range"] == "€20–44 per TAD trip"
    assert "benchmark" in benchmark["benchmark"]["basis"]
    assert national["ps5"]["value"] is None


def test_real_entry_point_conserves_mileage_and_writes_null_section_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aequitas.france import schemes
    from aequitas.france.feed_selection import select_nap_feeds
    from aequitas.france.network import NetworkTables, _l93_xy, write_route_tables

    raw = tmp_path / "raw"
    processed = tmp_path / "france"
    (raw / "nap_gtfs").mkdir(parents=True)
    with ZipFile(raw / "nap_gtfs" / "a.zip", "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type\nr,3\ntrain,2\n")
        feed.writestr("trips.txt", "route_id,service_id,trip_id\nr,s,a\nr,s,b\ntrain,s,c\n")
        feed.writestr("calendar_dates.txt", "service_id,date,exception_type\ns,20261202,1\n")
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,48,2\ny,48.01,2\nz,,\n")
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_sequence,stop_id,departure_time\n"
            "a,1,x,07:00:00\na,2,y,07:10:00\nb,1,x,07:30:00\nb,2,y,07:40:00\n"
            "c,1,x,08:00:00\nc,2,z,08:10:00\n",
        )
    geometry = pd.DataFrame({
        "feed": ["a"], "route_id": ["a:train"], "length_km": [4.0], "length_source": ["shapes"],
    })
    write_route_tables(
        NetworkTables(geometry, pd.DataFrame(), pd.DataFrame(), {}),
        tmp_path, mode="all", fingerprint="fixture-network",
    )
    x, y = _l93_xy([48.0], [2.0])[0]
    polygon = shapely.box(x - 100, y - 100, x + 100, y + 100)
    pd.DataFrame(
        {
            "code_iris": ["123450000"],
            "geometry": [shapely.to_wkb(polygon)],
        }
    ).to_parquet(raw / "fr1_iris_polygons_2154.parquet")
    pin_iris_polygons(raw)
    pd.DataFrame(
        {
            "iris_code": ["123450000"],
            "com": ["12345"],
            "fedi_decile": [1],
            "population": [100],
            "elderly_share": [0.2],
            "urban_rural": ["rural"],
            "region": ["bretagne"],
        }
    ).to_parquet(processed / "iris_table_bus.parquet")
    all_areas = pd.read_parquet(processed / "iris_table_bus.parquet").assign(
        trips_per_capita=0.3,
    )
    selection = select_nap_feeds(raw / "nap_gtfs")
    polygon_bytes = (raw / "fr1_iris_polygons_2154.parquet").read_bytes()
    all_areas.attrs["route_fallback"] = {
        "fingerprint": "fixture-network",
        "inputs": schemes.route_fallback_inputs(
            selection, hashlib.sha256(polygon_bytes).hexdigest(),
        ),
    }
    all_areas.to_parquet(processed / "iris_table_all.parquet")
    (processed / LINKS_CSV).write_text("aom_id,network,status\n", encoding="utf-8")
    _write_utpf_fixture(raw)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    output = tmp_path / "schemes.parquet"
    build(raw, processed, output, year=2027, scratch=scratch)
    metadata = json.loads(pq.read_metadata(output).metadata[b"aequitas_france_schemes"])
    assert metadata["reference_date"] == "2026-12-02"
    for mode in ("bus", "all"):
        assert metadata["mode_coverage"][mode]["outturn_central"] == "UTPF Chiffres clés 2023"
        assert metadata["mode_coverage"][mode]["utpf_networks_without_aom"] == [
            {"network": "Nowhere", "aom_reason": "fixture crosswalk reason", "page": "pp. 40-41"}
        ]
    rows = pd.read_parquet(output)
    assert set(rows.loc[rows["record_type"].eq("section"), "mode"]) == {"bus", "all"}
    assert set(metadata["service_sha256_by_mode"]) == {"bus", "all"}
    assert metadata["appraisal_method_sha256"] == appraisal_method_sha256()
    mileage = rows[rows["record_type"].eq("iris_mileage") & rows["mode"].eq("bus")]
    assert len(mileage) == 2
    assert mileage["scheduled_km"].sum() == pytest.approx(1.112 * 104, rel=0.001)
    assert mileage["scheduled_km"].nunique() == 1
    assert mileage["straight_line_km"].sum() == mileage["scheduled_km"].sum()
    assert mileage["baseline_boardings"].isna().all()
    assert mileage.loc[mileage["iris_code"].notna(), "headway_min"].item() == 30
    rail = rows[rows["record_type"].eq("iris_mileage") & rows["route_type"].eq(2)]
    assert rail["mode"].eq("all").all()
    assert rail["scheduled_km"].sum() == pytest.approx(4 * 52)
    missing_sections = rows["record_type"].eq("section") & rows["value"].isna()
    assert rows.loc[missing_sections, "reason"].notna().all()
    assert rows.loc[rows["record_type"].eq("section"), "price_year"].eq(2022).all()

    source_dir = raw / "schemes"
    source = source_dir / "official.csv"
    source.write_text("fixture")
    (source_dir / "SOURCES.txt").write_text(
        f"2026-12-04T12:00:00Z {hashlib.sha256(source.read_bytes()).hexdigest()} "
        f"{source.stat().st_size} {source.name} https://example.test/official.csv\n"
    )
    aom_register = raw / "cerema_aom_2026" / "base-rt-2026.ods"
    aom_register.parent.mkdir()
    aom_register.touch()
    monkeypatch.setattr(schemes, "load_commune_aom", lambda _: pd.DataFrame({
        "com": ["12345"], "aom_id": ["987654321"], "aom_name": ["Brest fixture"],
    }))
    (processed / "aom_outturn.csv").write_text(
        "aom,year,voyages,veh_km,source_file,page,scope\n"
        "123456789,2025,200,120,official.csv,row 2,urban_regular_bus_commercial\n"
        "987654321,2016,100,20,official.csv,row 3,published_network_context\n"
    )
    (processed / "bus_route_scope.csv").write_text(
        "feed,route_id,aom_id,scope,scope_reason\na,r,123456789,urban_regular_bus_commercial,\n"
    )
    all_areas.attrs["route_fallback"]["inputs"]["polygon_sha256"] = "stale"
    all_areas.to_parquet(processed / "iris_table_all.parquet")
    build(raw, processed, output, year=2027, scratch=scratch)
    rows = pd.read_parquet(output)
    rail = rows[rows["record_type"].eq("iris_mileage") & rows["route_type"].eq(2)]
    assert rail["scheduled_km"].isna().all()
    mileage = rows[rows["record_type"].eq("iris_mileage") & rows["mode"].eq("bus")]
    assert mileage["calibrated_km"].sum() == pytest.approx(120.0)
    assert mileage["baseline_boardings"].sum() == pytest.approx(200.0)
    all_mileage = rows[rows["record_type"].eq("iris_mileage") & rows["mode"].eq("all")]
    assert all_mileage["baseline_boardings"].sum() == pytest.approx(200.0)
    assert all_mileage.loc[all_mileage["route_type"].eq(2), "baseline_boardings"].isna().all()
    aom = rows.loc[rows["record_type"].eq("aom_validation") & rows["aom_id"].eq("123456789")].iloc[
        0
    ]
    assert aom["year"] == 2025 and aom["source_file"] == "official.csv"
    assert aom["source_url"] == "https://example.test/official.csv"
    a7 = rows.loc[rows["section_id"].eq("a7") & rows["region"].eq("all")].iloc[0]
    provenance = json.loads(a7["stats_json"])["aom_outturn"][0]
    assert provenance["page"] == "row 2"
    assert provenance["calibration_reason"] is None
    rejected = json.loads(a7["stats_json"])["aom_outturn"][1]
    assert rejected["aom_id"] == "987654321"
    assert "bus split" in rejected["calibration_reason"]
    for exhibit in ("j1", "j3"):
        scoped = rows["section_id"].eq(exhibit) & rows["region"].eq("all")
        stat = rows.loc[scoped, "stats_json"].iloc[0]
        assert rejected in json.loads(stat)["aom_outturn"]


def _write_utpf_fixture(raw: Path) -> None:
    from aequitas.france import utpf

    folder = raw / utpf.UTPF_SUBDIR
    folder.mkdir(parents=True)
    networks = folder / utpf.NETWORKS_CSV
    networks.write_text(
        ",".join(utpf.NETWORK_COLUMNS) + "\n"
        "Elsewhere,3,10,100,200,5,10,50,bus_only,false,false,true,40-41,\n"
        "Nowhere,3,10,100,200,5,10,50,bus_only,false,false,true,40-41,\n"
    )
    (folder / utpf.CROSSWALK_CSV).write_text(
        ",".join(utpf.CROSSWALK_COLUMNS) + "\n"
        "Elsewhere,555555555,CA Elsewhere,principal_commune,,\n"
        "Nowhere,,,unmatched,fixture crosswalk reason,\n"
    )
    (folder / "SOURCE.json").write_text(json.dumps({
        "url": "https://example.test/utpf.pdf",
        "derived": {utpf.NETWORKS_CSV: {
            "sha256": hashlib.sha256(networks.read_bytes()).hexdigest(),
        }},
    }))
    (raw / "schemes" / "bhns_routes.csv").write_text(BHNS_HEADER)


def test_feed_without_calendar_is_null_and_listed(tmp_path: Path) -> None:
    from aequitas.france.network import _l93_xy
    from aequitas.france.schemes import IrisLocator, collect_supply

    feed_path = tmp_path / "no-calendar.zip"
    with ZipFile(feed_path, "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type\nr,3\n")
        feed.writestr("trips.txt", "route_id,service_id,trip_id\nr,s,a\n")
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,48,2\n")
        feed.writestr("stop_times.txt", "trip_id,stop_sequence,stop_id\na,1,x\n")
    x, y = _l93_xy([48.0], [2.0])[0]
    locator = IrisLocator(
        pd.Series(["123450000"]).to_numpy(),
        shapely.STRtree([shapely.box(x - 100, y - 100, x + 100, y + 100)]),
    )
    scope = pd.DataFrame(columns=["feed", "route_id", "aom_id"])
    mileage, _, _, metadata = collect_supply(
        [feed_path], locator, scope, sample_week("2026-12-02"), 2027, 2, tmp_path
    )
    assert metadata["excluded_feeds"][feed_path.name] == "no calendar tables"
    assert metadata["route_scope"] == [
        {
            "feed": "no-calendar",
            "route_id": "r",
            "aom_id": None,
            "scope": "unscoped",
            "scope_reason": "No reviewed regular urban bus route-to-AOM match.",
        }
    ]
    assert pd.isna(mileage.loc[mileage["iris_code"].eq("123450000"), "scheduled_km"].item())


def _one_iris_locator() -> IrisLocator:
    from aequitas.france.network import _l93_xy

    x, y = _l93_xy([48.0], [2.0])[0]
    return IrisLocator(
        pd.Series(["123450000"]).to_numpy(),
        shapely.STRtree([shapely.box(x - 100, y - 100, x + 100, y + 100)]),
    )


def test_conflicting_trip_id_is_quarantined_and_other_trips_kept(tmp_path: Path) -> None:
    from aequitas.france.schemes import collect_supply

    feed_path = tmp_path / "conflict.zip"
    with ZipFile(feed_path, "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type\nr,3\n")
        # Trip "a" is listed under two services, so its stop times are ambiguous.
        feed.writestr("trips.txt", "route_id,service_id,trip_id\nr,s,a\nr,t,a\nr,s,b\n")
        feed.writestr(
            "calendar_dates.txt",
            "service_id,date,exception_type\ns,20261202,1\nt,20261202,1\n",
        )
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,48,2\ny,48.01,2\n")
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_sequence,stop_id,departure_time\n"
            "a,1,x,07:00:00\na,2,y,07:10:00\nb,1,x,08:00:00\nb,2,y,08:10:00\n",
        )
    trips, stops = read_feed(feed_path, sample_week("2026-12-02"), reference_day=2)
    assert trips["trip_id"].tolist() == ["b"]
    assert trips["days"].tolist() == [4]
    assert stops.index.tolist() == ["x", "y"]
    assert trips.attrs["repair_audit"]["conflicting_trip_id"] == {
        "trips.txt": 2,
        "stop_times.txt": 2,
        "frequencies.txt": 0,
        "trip_ids": ["a"],
    }

    scope = pd.DataFrame(columns=["feed", "route_id", "aom_id"])
    _, _, _, metadata = collect_supply(
        [feed_path], _one_iris_locator(), scope, sample_week("2026-12-02"), 2027, 2, tmp_path
    )
    assert metadata["feeds_failed"] == {}
    assert metadata["active_feeds"] == 1
    repairs = metadata["gtfs_repairs"][feed_path.name]
    assert repairs["conflicting_trip_id"]["trip_ids"] == ["a"]
    json.dumps(metadata["gtfs_repairs"])


def test_feed_without_stops_is_excluded_with_reason(tmp_path: Path) -> None:
    from aequitas.france.schemes import collect_supply

    feed_path = tmp_path / "no-stops.zip"
    with ZipFile(feed_path, "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type\nr,3\n")
        feed.writestr("trips.txt", "route_id,service_id,trip_id\nr,s,a\n")
        feed.writestr("calendar_dates.txt", "service_id,date,exception_type\ns,20261202,1\n")
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_sequence,stop_id,departure_time\na,1,x,07:00:00\na,2,y,07:10:00\n",
        )
    trips, stops = read_feed(feed_path, sample_week("2026-12-02"), reference_day=2)
    assert trips.empty and stops.empty
    assert trips.attrs["excluded_reason"] == "missing stops.txt"

    scope = pd.DataFrame(columns=["feed", "route_id", "aom_id"])
    _, _, _, metadata = collect_supply(
        [feed_path], _one_iris_locator(), scope, sample_week("2026-12-02"), 2027, 2, tmp_path
    )
    assert metadata["excluded_feeds"] == {feed_path.name: "missing stops.txt"}
    assert metadata["feeds_failed"] == {}
    assert metadata["active_feeds"] == 0


@pytest.mark.parametrize(
    ("calendar", "reason"),
    [
        (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date\n"
            "s,1,1,1,1,1,0,0,20261101\n",
            "missing end_date",
        ),
        ("", "no header"),
        (
            b"\xff,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            b"s,1,1,1,1,1,0,0,20261202,20261202\n",
            "invalid UTF-8",
        ),
    ],
)
def test_malformed_calendar_keeps_service_from_valid_calendar_dates(
    tmp_path: Path, calendar: str | bytes, reason: str
) -> None:
    from aequitas.france.schemes import collect_supply

    feed_path = tmp_path / "bad-calendar.zip"
    with ZipFile(feed_path, "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type\nr,3\n")
        feed.writestr("trips.txt", "route_id,service_id,trip_id\nr,s,a\n")
        # calendar.txt cannot be interpreted; calendar_dates.txt alone supplies service.
        feed.writestr("calendar.txt", calendar)
        feed.writestr("calendar_dates.txt", "service_id,date,exception_type\ns,20261202,1\n")
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,48,2\ny,48.01,2\n")
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_sequence,stop_id,departure_time\na,1,x,07:00:00\na,2,y,07:10:00\n",
        )
    trips, stops = read_feed(feed_path, sample_week("2026-12-02"), reference_day=2)
    assert "excluded_reason" not in trips.attrs
    assert trips["trip_id"].tolist() == ["a"]
    assert trips["days"].tolist() == [4]
    assert stops.index.tolist() == ["x", "y"]
    ignored = {"calendar.txt": reason}
    assert trips.attrs["repair_audit"]["ignored_calendar_tables"] == ignored

    scope = pd.DataFrame(columns=["feed", "route_id", "aom_id"])
    _, _, _, metadata = collect_supply(
        [feed_path], _one_iris_locator(), scope, sample_week("2026-12-02"), 2027, 2, tmp_path
    )
    assert metadata["excluded_feeds"] == {}
    assert metadata["feeds_failed"] == {}
    assert metadata["active_feeds"] == 1
    assert metadata["gtfs_repairs"][feed_path.name]["ignored_calendar_tables"] == ignored


@pytest.mark.parametrize(
    ("bad_row", "reason"),
    [
        ('"unterminated\n', "rejected_calendar_rows"),
        ('"s"bad,20261202,2\n', "rejected_calendar_rows"),
        ("s,20261202,2,surplus\n", "rejected_calendar_rows"),
        ("s,20261202\n", "padded_calendar_rows"),
        (b"\xff,20261202,2\n", "rejected_calendar_rows"),
    ],
)
def test_malformed_calendar_dates_keeps_valid_base_calendar(
    tmp_path: Path, bad_row: str | bytes, reason: str
) -> None:
    path = tmp_path / "bad-exceptions.zip"
    with ZipFile(path, "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type\nr,3\n")
        feed.writestr("trips.txt", "route_id,service_id,trip_id\nr,s,a\n")
        feed.writestr(
            "calendar.txt",
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            "s,0,0,1,0,0,0,0,20261202,20261202\n",
        )
        feed.writestr(
            "calendar_dates.txt",
            b"service_id,date,exception_type\ns,20261202,2\n"
            + (bad_row.encode() if isinstance(bad_row, str) else bad_row)
            + b"s,20261203,1\n",
        )
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,48,2\ny,48.01,2\n")
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_sequence,stop_id,departure_time\na,1,x,07:00:00\na,2,y,07:10:00\n",
        )
    trips, _ = read_feed(path, sample_week("2026-12-02"), reference_day=3)
    audit = trips.attrs["repair_audit"]
    assert trips["days"].tolist() == [8]
    assert audit[reason] == {"calendar_dates.txt": 1}
    assert "ignored_calendar_tables" not in audit


def test_calendar_pads_short_rows_and_whitespace_and_audits_only_rejected_rows(
    tmp_path: Path,
) -> None:
    path = tmp_path / "ragged-calendar.zip"
    with ZipFile(path, "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type\nr,3\n")
        feed.writestr("trips.txt", "route_id,service_id,trip_id\nr,s,a\n")
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,48,2\ny,48.01,2\n")
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_sequence,stop_id,departure_time\na,1,x,07:00:00\na,2,y,07:10:00\n",
        )
        feed.writestr(
            "calendar.txt",
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
            "start_date,end_date,optional\n"
            "s,0,0,0,1,0,0,0,20261202,20261202,,surplus\n"
            "   \t\n"
            "s,0,0,1,0,0,0,0,20261202,20261202\n"
            '"service"bad,0,0,1,0,0,0,0,20261202,20261202,\n',
        )
    trips, _ = read_feed(path, sample_week("2026-12-02"), reference_day=2)
    assert trips["days"].tolist() == [4]
    audit = trips.attrs["repair_audit"]
    assert audit["padded_calendar_rows"] == {"calendar.txt": 2}
    assert audit["rejected_calendar_rows"] == {"calendar.txt": 2}
    assert "ignored_calendar_tables" not in audit


@pytest.mark.parametrize("surplus", [",", ", ,\t"])
def test_calendar_keeps_base_service_with_blank_surplus(tmp_path: Path, surplus: str) -> None:
    path = tmp_path / "trailing-calendar.zip"
    with ZipFile(path, "w") as feed:
        feed.writestr(
            "agency.txt",
            "agency_name,agency_url,agency_timezone\nTransit,https://example.org,Europe/Paris,\n",
        )
        feed.writestr("routes.txt", "route_id,route_type\nr,3\n")
        feed.writestr("trips.txt", "route_id,service_id,trip_id\nr,s,a\n")
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,48,2\ny,48.01,2\n")
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_sequence,stop_id,departure_time\na,1,x,07:00:00\na,2,y,07:10:00\n",
        )
        feed.writestr(
            "calendar.txt",
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
            "start_date,end_date\n"
            f"s,0,0,1,0,0,0,0,20261202,20261202{surplus}\n",
        )

    trips, _ = read_feed(path, sample_week("2026-12-02"), reference_day=2)

    assert trips["days"].tolist() == [4]
    audit = trips.attrs["repair_audit"]
    assert audit["surplus_empty_fields"] == {"agency.txt": 1, "calendar.txt": 1}
    assert "rejected_calendar_rows" not in audit


def test_money_has_one_price_year(tmp_path: Path) -> None:
    from aequitas.france.schemes import load_france_scheme_data

    folder = tmp_path / "france"
    folder.mkdir()
    (folder / "bus_appraisals.yaml").write_text(
        """- country: france
  scenario: ps1
  region: bretagne
  urban_rural: all
  opening_year: 2027
  price_year: 2016
  source_title: Fixture
  url: https://example.test/appraisal
  table_page: Fixture costs
  capital_cost: 1000
  annual: {local_operating_cost: 100, local_fare_per_trip: 0}
""",
        encoding="utf-8",
    )
    rows = section_rows(
        pd.DataFrame(
            {
                "fedi_decile": [1, 2],
                "region": ["bretagne", "bretagne"],
                "urban_rural": ["rural", "rural"],
                "headway_min": [30.0, 10.0],
                "scheduled_km": [100.0, 25.0],
                "baseline_boardings": [200.0, 100.0],
            }
        ),
        2027,
    )
    table = pa.Table.from_pandas(pd.DataFrame(rows).assign(record_type="section"))
    metadata = {"appraisal_method_sha256": appraisal_method_sha256()}
    table = table.replace_schema_metadata({SCHEME_METADATA: json.dumps(metadata).encode()})
    pq.write_table(table, folder / "schemes.parquet")
    data = load_france_scheme_data(tmp_path)
    base = parameters("france")["price_year"].value
    study = data["bus_appraisals"]["bretagne", "all", "bus", "ps1"]
    assert study.price_year == base == 2022
    assert study.capital_cost == pytest.approx(1000 * 112.01 / 100.18, abs=1e-6)
    assert study.annual.local_operating_cost == pytest.approx(100 * 112.01 / 100.18, abs=1e-6)
    assert study.annual.local_fare_per_trip == 0
    parquet = pq.read_table(folder / "schemes.parquet").to_pandas()
    assert parquet["price_year"].eq(base).all()
    for key, row in data["scheme_screens"].items():
        if key in {
            ("bretagne", "all", "bus", section) for section in ("ps1", "j1", "j2", "j3")
        }:
            assert "price_year" not in row
            assert row["unavailable"]["value"] == "scheme screen predates the reviewed appraisal"
            continue
        assert row["price_year"] == base
        for field in ("value", "opex_low_eur", "opex_high_eur", "benchmark_low", "benchmark_high"):
            if field in row and row[field] is None:
                assert row["unavailable"][field]


def test_loti_and_cerema_screens_preserve_units_and_availability() -> None:
    from aequitas.france.schemes import a7_cost_screen, carbon_screen, procurement_screen

    for mode in ("bus", "tram", "metro", "all"):
        carbon = carbon_screen(mode, 2027)
        assert carbon["car_diversion_share"] is None
        assert carbon["other_diversion_contexts"][0]["value"] == {
            "tram": [0.02, 0.10], "metro": [0.049, 0.072],
        }

    assert a7_cost_screen(10, None, 2027)["opex_low_eur"] is None
    gap = a7_cost_screen(10, 4, 2027)
    assert gap["additional_vehicle_km"] == 40
    assert gap["opex_low_eur"] == pytest.approx(40 * 2 * 1.1201)
    assert gap["opex_high_eur"] == pytest.approx(3 * gap["opex_low_eur"])
    assert gap["unit"] == "EUR per reference weekday"

    tender = procurement_screen(3)
    assert tender["procurement_low_eur"] is None
    assert tender["published_procurement_low_eur"] == 600_000
    assert tender["published_procurement_high_eur"] == 750_000
    assert tender["operating_cost_change_eur"] is None
    assert "one" in tender["basis"].lower()
    assert procurement_screen(None)["published_procurement_low_eur"] is None


def test_outturn_reader_selects_latest_year_per_aom(tmp_path: Path) -> None:
    from aequitas.france.schemes import read_outturn

    raw, processed = tmp_path / "raw", tmp_path / "processed"
    raw.mkdir()
    processed.mkdir()
    src = raw / "outturn.csv"
    src.write_text("source", encoding="utf-8")
    (raw / "SOURCES.txt").write_text(
        f"2026-12-04T12:00:00Z {hashlib.sha256(src.read_bytes()).hexdigest()} "
        f"{src.stat().st_size} outturn.csv https://example.test/outturn.csv\n"
    )
    (processed / "aom_outturn.csv").write_text(
        "aom,year,voyages,veh_km,source_file,page\n"
        "123456789,2017,100,50,outturn.csv,row 1\n"
        "123456789,2024,120,60,outturn.csv,row 2\n"
        "987654321,2017,200,75,outturn.csv,row 3\n"
    )
    outturn, _ = read_outturn(raw, processed)
    assert outturn.set_index("aom_id")["year"].to_dict() == {"123456789": 2024, "987654321": 2017}
    assert outturn["source_url"].eq("https://example.test/outturn.csv").all()


def test_route_parquet_fallback_prices_only_traced_positive_a7_gaps(tmp_path: Path) -> None:
    from aequitas.france import network
    from aequitas.france.schemes import _a7_gap, read_route_lengths

    path = tmp_path / "sample.zip"
    with ZipFile(path, "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type\nr,3\n")
        feed.writestr("trips.txt", "trip_id,route_id,service_id\nt,r,s\n")
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,48,2\ny,,\n")
        feed.writestr("calendar_dates.txt", "service_id,date,exception_type\ns,20261202,1\n")
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_sequence,stop_id,departure_time\nt,1,x,07:00:00\nt,2,y,07:30:00\n",
        )
    geometry = pd.DataFrame(
        {
            "feed": ["sample", "other", "sample", "sample"],
            "route_id": ["sample:r", "other:r", "sample:ambiguous", "sample:ambiguous"],
            "length_km": [4.0, 10.0, 3.0, 5.0],
            "length_source": ["stop_sequence", "shapes", "shapes", "shapes"],
        }
    )
    network.write_route_tables(
        network.NetworkTables(geometry, pd.DataFrame(), pd.DataFrame(), {}),
        tmp_path, mode="bus", fingerprint="test-network",
    )
    routes = read_route_lengths(tmp_path / "france", "bus", "test-network")
    assert "ambiguous" not in routes["sample"].index
    trips, _ = read_feed(path, sample_week("2026-12-02"), route_lengths=routes["sample"])
    assert trips["length_km"].item() == 4
    assert trips["length_source"].item() == "route_stop_sequence"
    areas = pd.DataFrame(
        {
            "iris_code": ["010010000", "010020000"],
            "trips_per_capita": [0.1, 0.05],
            "population": [100, 100],
            "route_km": [4.0, None],
            "reference_route_parquet_km": [10.0, None],
            "reference_straight_line_km": [10.0, None],
        }
    )
    patterns = pd.DataFrame({
        "iris_code": ["010010000"], "feed": ["sample"], "route_id": ["r"], "pattern": [1],
        "weekday_runs": [1], "boardable_stops": [1], "length_km": [trips["length_km"].item()],
        "uses_route_parquet": [True], "uses_stop_distances": [True],
    })
    gap = _a7_gap(areas, 0.2, 2027, patterns)
    assert gap["weekday_departure_gap"] == pytest.approx(25)
    assert gap["opex_low_eur"] is None
    assert gap["covered_additional_vehicle_km"] == pytest.approx(40)
    assert gap["covered_opex_high_eur"] == pytest.approx(40 * 6 * 1.1201)
    assert gap["missing_route_length_iris"] == ["010020000"]
    assert gap["priced_iris_using_route_parquet"] == gap["priced_iris_using_stop_distances"] == 1
    complete = _a7_gap(areas.iloc[:1], 0.2, 2027, patterns)
    assert complete["opex_high_eur"] == pytest.approx(gap["covered_opex_high_eur"])


def test_gtfs_frequency_effect_uses_boardable_same_service_intervals(tmp_path: Path) -> None:
    from aequitas.france.schemes import (
        _feed_supply,
        scheduled_frequency_penalty,
    )

    path = tmp_path / "sample.zip"
    with ZipFile(path, "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type\nr,3\n")
        feed.writestr("trips.txt", "trip_id,route_id,service_id\na,r,s\nb,r,s\nc,r,s\nd,r,s\n")
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,48,2\ny,48.01,2\nz,48.02,2\n")
        feed.writestr("calendar_dates.txt", "service_id,date,exception_type\ns,20261202,1\n")
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_sequence,stop_id,departure_time,pickup_type\n"
            "a,1,x,07:00:00,0\na,2,y,07:10:00,1\n"
            "b,1,x,07:30:00,0\nb,2,y,07:40:00,1\n"
            "c,1,x,07:10:00,1\nc,2,y,07:20:00,1\n"
            "d,1,x,07:20:00,0\nd,2,z,07:30:00,1\n",
        )
    trips, _ = read_feed(path, sample_week("2026-12-02"))
    _, gaps, patterns = _feed_supply(
        trips,
        pd.DataFrame({"stop_id": ["x", "y", "z"], "iris_code": ["A", "B", "C"]}),
        pd.DataFrame({"trip_row": [0, 1, 2, 3], "annual": [1] * 4, "reference": [True] * 4}),
        pd.DataFrame({"route_id": ["r"], "aom_id": ["123456789"]}),
        catchments=pd.DataFrame(
            {"stop_id": ["x", "x", "y", "z"], "iris_code": ["A", "B", "B", "C"]},
        ),
    )
    # Both stop patterns serve A and B via x. Last stops and pickup_type 1 do not serve riders.
    assert set(patterns["iris_code"]) == {"A", "B"}
    assert sorted(patterns["weekday_runs"]) == [1, 1, 2, 2]
    assert patterns["boardable_stops"].eq(1).all()
    inferred = gaps[gaps["intervals"].gt(0)].iloc[0]
    assert inferred["headway"] == 30 and inferred["intervals"] == 1
    assert set(gaps["stop_id"]) == {"x"}
    assert scheduled_frequency_penalty(pd.Series([20, 120, 160])).tolist() == [15, 50, 60]
    areas = pd.DataFrame(
        {
            "region": ["bretagne"],
            "headway_min": [30.0],
            "scheduled_km": [100.0],
            "baseline_boardings": [200.0],
            "gtfs_wait_intervals": [inferred["intervals"]],
        }
    )
    estimate = frequency_screen(areas, 20, 2027)
    assert estimate["schedule_wait_iris"] == 1
    assert estimate["generalised_time_change_min"] == pytest.approx(3.5)
    assert estimate["annual_time_benefit_eur"] > 0
    assert "illustrative" in estimate["time_method"]["table_page"]
    assert (
        frequency_screen(areas.assign(gtfs_wait_intervals=0), 20, 2027)["annual_time_benefit_eur"]
        is None
    )


def test_deadhead_inclusive_bus_outturn_calibrates_boardings_by_scheduled_share() -> None:
    from aequitas.france.schemes import outturn_provenance
    from scripts.fr_aom_outturn import TCU_BUS_SCOPE

    supply = pd.DataFrame(
        {
            "aom_id": ["a", "a", "b"],
            "iris_code": ["1", "2", "3"],
            "scheduled_km": [60.0, 40.0, 50.0],
        }
    )
    source = pd.DataFrame(
        {
            "aom_id": ["a", "b"],
            "year": [2016, 2016],
            "vehicle_km": [110.0, 100.0],
            "boardings": [220.0, 100.0],
            "scope": [TCU_BUS_SCOPE, TCU_BUS_SCOPE],
            "source_file": ["open-data-tcu-dataenq.csv"] * 2,
            "page": ["enq_id=33", "enq_id=33"],
            "source_url": ["https://example.test/tcu.csv"] * 2,
        }
    )
    allocated, report = calibrate_outturn(supply, source)
    rows = report.set_index("aom_id")
    # a: 100/110 lies inside 1 - 0.2277 .. 1 - 0.084, the cited deadhead share range.
    assert rows.loc["a", "coverage_ratio"] == pytest.approx(100 / 110)
    assert allocated["calibrated_km"].iloc[:2].tolist() == pytest.approx([60, 40])
    assert allocated["baseline_boardings"].iloc[:2].tolist() == pytest.approx([132, 88])
    assert rows.loc["a", "rate_basis"] == "boardings per scheduled vehicle-km"
    assert pd.isna(rows.loc["a", "calibration_reason"])
    # b: 50/100 is below 1 - 0.2277, so no boardings are allocated.
    assert pd.isna(allocated["baseline_boardings"].iloc[2])
    assert "deadhead share range" in rows.loc["b", "calibration_reason"]
    provenance = outturn_provenance(report)["a"]
    assert provenance["year"] == 2016
    assert provenance["scope"] == TCU_BUS_SCOPE
    assert provenance["includes_deadhead"] is True
    assert provenance["rate_basis"] == "boardings per scheduled vehicle-km"
    json.dumps(outturn_provenance(report), allow_nan=False)
    # All-mode supply cannot take a bus-only boarding total.
    _, all_modes = calibrate_outturn(supply, source, mode="all")
    assert all_modes["calibration_factor"].isna().all()
    assert all_modes.set_index("aom_id")["calibration_reason"].str.contains("deadhead").all()


@pytest.mark.parametrize(("scheduled", "calibrated"), [
    (95.0, False),  # inside the old uncited 0.75/1.25 widening, outside 1 - share
    (70.0, False),
    (80.0, True),
    (91.0, True),
])
def test_deadhead_scope_band_is_the_cited_deadhead_range_alone(
    scheduled: float, calibrated: bool,
) -> None:
    supply = pd.DataFrame({"aom_id": ["a"], "iris_code": ["1"], "scheduled_km": [scheduled]})
    source = pd.DataFrame({
        "aom_id": ["a"], "year": [2023], "vehicle_km": [100.0], "boardings": [200.0],
        "scope": [BUS_DEADHEAD_SCOPE],
    })
    _, report = calibrate_outturn(supply, source)
    row = report.set_index("aom_id").loc["a"]
    assert pd.notna(row["calibration_factor"]) is calibrated
    if not calibrated:
        low, high = parameters("france")["deadhead_share_range"].value
        assert "deadhead share range" in row["calibration_reason"]
        assert "75" not in row["calibration_reason"]
        assert f"{1 - high:.1%}" in row["calibration_reason"]
        assert f"{1 - low:.1%}" in row["calibration_reason"]


@pytest.mark.parametrize("scheduled", [10.0, 60.0, 100.0, 140.0])
def test_commercial_scope_outturn_has_no_uncited_coverage_band(scheduled: float) -> None:
    # FR-05c: no source sets a tolerance between scheduled and commercial bus-km,
    # so a scope-matched commercial row calibrates at any observed ratio.
    supply = pd.DataFrame({"aom_id": ["a"], "iris_code": ["1"], "scheduled_km": [scheduled]})
    source = pd.DataFrame({
        "aom_id": ["a"], "year": [2023], "vehicle_km": [100.0], "boardings": [200.0],
        "scope": [OUTTURN_SCOPE],
    })
    allocated, report = calibrate_outturn(supply, source)
    row = report.set_index("aom_id").loc["a"]
    assert row["coverage_ratio"] == pytest.approx(scheduled / 100)
    assert row["calibration_factor"] == pytest.approx(100 / scheduled)
    assert pd.isna(row["calibration_reason"])
    assert allocated["baseline_boardings"].tolist() == pytest.approx([200.0])


def test_partly_linked_aom_stays_null_and_fully_linked_aom_calibrates(tmp_path: Path) -> None:
    # FR-05c ruling: calibrate only when every network of the AOM is linked to a
    # feed in the FR-05b link table. No numeric threshold.
    (tmp_path / LINKS_CSV).write_text(
        "aom_id,network,status,feed,source_url,reason\n"
        "a,Réseau A1,linked,f1,https://example.org/a1,\n"
        "a,Réseau A2,unlinked,,,No dataset lists legal owner SIREN a.\n"
        "b,Réseau B,linked,f2,https://example.org/b,\n",
        encoding="utf-8",
    )
    unlinked = read_network_links(tmp_path)
    assert unlinked == {"a": ["Réseau A2"]}
    supply = pd.DataFrame({
        "aom_id": ["a", "b"], "iris_code": ["1", "2"], "scheduled_km": [40.0, 80.0],
    })
    source = pd.DataFrame({
        "aom_id": ["a", "b"], "year": [2023, 2023], "vehicle_km": [100.0, 100.0],
        "boardings": [200.0, 300.0], "scope": [OUTTURN_SCOPE, OUTTURN_SCOPE],
    })
    allocated, report = calibrate_outturn(supply, source, unlinked_networks=unlinked)
    rows = report.set_index("aom_id")
    assert rows.loc["a", "coverage_ratio"] == pytest.approx(0.4)
    assert rows.loc["b", "coverage_ratio"] == pytest.approx(0.8)
    assert pd.isna(rows.loc["a", "calibration_factor"])
    assert "Réseau A2" in rows.loc["a", "calibration_reason"]
    assert "Réseau A1" not in rows.loc["a", "calibration_reason"]
    assert rows.loc["b", "calibration_factor"] == pytest.approx(100 / 80)
    assert pd.isna(rows.loc["b", "calibration_reason"])
    boardings = allocated.set_index("aom_id")["baseline_boardings"]
    assert pd.isna(boardings["a"])
    assert boardings["b"] == pytest.approx(300.0)


def test_network_links_reject_unknown_status(tmp_path: Path) -> None:
    (tmp_path / LINKS_CSV).write_text(
        "aom_id,network,status\na,Réseau A,maybe\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="status"):
        read_network_links(tmp_path)


def test_network_links_missing_table_is_an_error(tmp_path: Path) -> None:
    # A missing link table must not silently switch the full-link gate off.
    with pytest.raises(FileNotFoundError, match=LINKS_CSV):
        read_network_links(tmp_path)


def test_multimodal_outturn_without_bus_split_is_excluded_with_reason() -> None:
    from scripts.fr_aom_outturn import NETWORK_SCOPE, TCU_NETWORK_SCOPE

    supply = pd.DataFrame({"aom_id": ["a", "b"], "scheduled_km": [100.0, 100.0]})
    source = pd.DataFrame(
        {
            "aom_id": ["a", "b"],
            "year": [2024, 2016],
            "vehicle_km": [100.0, 100.0],
            "boardings": [200.0, 200.0],
            "scope": [NETWORK_SCOPE, TCU_NETWORK_SCOPE],
        }
    )
    allocated, report = calibrate_outturn(supply, source)
    assert allocated["baseline_boardings"].isna().all()
    assert report["coverage_ratio"].isna().all()
    assert report["calibration_reason"].str.contains("bus split").all()
    assert outturn_provenance_scope(report) == {"a": NETWORK_SCOPE, "b": TCU_NETWORK_SCOPE}


def outturn_provenance_scope(report: pd.DataFrame) -> dict:
    from aequitas.france.schemes import outturn_provenance

    return {aom: item["scope"] for aom, item in outturn_provenance(report).items()}


def _scheme_areas(**columns: list) -> pd.DataFrame:
    base = {
        "iris_code": ["a", "b", "c"],
        "fedi_decile": [1, 2, 3],
        "evening_isolated": [False, False, False],
        "urban_rural": ["rural", "rural", "rural"],
        "region": ["bretagne", "bretagne", "bretagne"],
        "headway_min": [30.0, 10.0, 10.0],
        "scheduled_km": [100.0, 100.0, 100.0],
        "baseline_boardings": [None, 50.0, 50.0],
    }
    base.update(columns)
    return pd.DataFrame(base)


def _national(rows: list[dict]) -> dict[str, dict]:
    return {
        row["section_id"]: row
        for row in rows
        if row["region"] == "all" and row["urban_rural"] == "all"
    }


def test_a7_target_is_population_weighted_median_over_populated_iris() -> None:
    """Two small IRIS with no service and one large served IRIS.

    The unweighted median is 0, which used to give a €0 gap and no ps4 AOMs.
    The population-weighted median over IRIS with population > 0 is 2.
    """
    areas = _scheme_areas(
        trips_per_capita=[0.0, 0.0, 2.0],
        population=[10, 10, 1000],
        route_km=[1.0, 1.0, 1.0],
        aom_id=["200000001", "200000001", "200000002"],
        aom_name=["CA Petite", "CA Petite", "Métropole Grande"],
    )
    patterns = pd.DataFrame({
        "iris_code": ["a", "b"], "feed": ["sample", "sample"], "route_id": ["r", "r"],
        "pattern": [1, 1], "weekday_runs": [10, 10], "boardable_stops": [1, 1],
        "length_km": [1.0, 1.0], "uses_route_parquet": [False, False],
        "uses_stop_distances": [False, False],
    })
    national = _national(section_rows(areas, 2027, boarding_patterns=patterns))
    gap = json.loads(national["a7"]["stats_json"])
    assert gap["target_trips_per_capita"] == pytest.approx(2.0)
    assert "population-weighted" in gap["target_method"]
    assert gap["weekday_departure_gap"] == pytest.approx(40)
    assert gap["opex_low_eur"] > 0
    tender = json.loads(national["ps4"]["stats_json"])
    assert tender["aom_ids"] == ["200000001"] and tender["lots"] == 1


def test_population_weighted_median_matches_plain_median_for_equal_weights() -> None:
    from aequitas.france.policy import population_weighted_median_tpc

    equal = pd.DataFrame({"trips_per_capita": [0.0, 2.0], "population": [5, 5]})
    assert population_weighted_median_tpc(equal) == pytest.approx(1.0)
    empty_iris = pd.DataFrame({"trips_per_capita": [0.0, 0.0, 3.0], "population": [0, 0, 7]})
    assert population_weighted_median_tpc(empty_iris) == pytest.approx(3.0)
    assert population_weighted_median_tpc(empty_iris.iloc[:2]) is None


@pytest.mark.parametrize("mode", ["bus", "all"])
def test_a7_zero_national_target_observed_subtotal_depends_on_scored_scope(mode: str) -> None:
    areas = _scheme_areas(
        trips_per_capita=[None, 0.0, 0.0],
        population=[10, 10, 1000],
        route_km=[1.0, 1.0, 1.0],
        region=["bretagne", "normandie", "normandie"],
    )
    gaps = {
        row["region"]: json.loads(row["stats_json"]) for row in section_rows(areas, 2027, mode=mode)
        if row["section_id"] == "a7" and row["urban_rural"] == "all"
    }
    subtotal = "partial_observed_weekday_departure_gap"
    assert gaps["all"]["target_trips_per_capita"] == 0
    assert gaps["all"][subtotal] == 0
    assert gaps["all"]["weekday_departure_gap"] is None
    assert gaps["bretagne"][subtotal] is None
    assert "unknown" in gaps["bretagne"]["unavailable"][subtotal]
    assert gaps["normandie"]["weekday_departure_gap"] == 0
    assert gaps["normandie"]["opex_low_eur"] == gaps["normandie"]["covered_opex_low_eur"] == 0


def test_j1_and_j3_reasons_name_the_rejected_aom_outturn() -> None:
    rejected = {
        "aom_id": "242900314",
        "year": 2024,
        "scope": "published_network_context",
        "calibration_reason": "Reported total covers more than regular bus; no bus split.",
    }
    areas = _scheme_areas(
        gtfs_wait_intervals=[2, 2, 2],
        aom_outturn=[[rejected], None, None],
    )
    national = _national(section_rows(areas, 2027))
    j1 = national["j1"]
    assert j1["value"] is None
    assert "242900314" in j1["reason"] and "no bus split" in j1["reason"]
    assert "Needs regular-bus boardings" not in j1["reason"]
    carbon = json.loads(national["j3"]["stats_json"])
    assert "242900314" in carbon["unavailable"]["avoided_car_km_low"]


@pytest.mark.parametrize("mode", ["bus", "bhns"])
def test_tcsp393_modal_transfer_stays_in_internal_evidence(mode: str) -> None:
    from aequitas.france.schemes import carbon_screen

    screen = carbon_screen(mode, 2027, gross_tonnes=1.5)
    for endpoint in ("low", "high"):
        for metric in (
            f"car_trips_replaced_{endpoint}", f"avoided_car_km_{endpoint}",
            f"avoided_car_tonnes_{endpoint}", f"avoided_car_value_{endpoint}_eur",
            f"net_tonnes_saved_{endpoint}", f"net_carbon_value_{endpoint}_eur",
        ):
            assert screen[metric] is None, metric
            assert "scope-matched" in screen["unavailable"][metric], metric
    assert screen["car_diversion_share"] is None
    assert "hypothetical_modal_transfer" not in json.dumps(screen)
    assert "TCSP 393" not in json.dumps(screen)
    internal = parameters("france")["tcsp393_modal_transfer_sensitivity"]
    assert internal.value == [2.4, 3.8]
    assert "originating mode" in internal.table_page


def test_procurement_screen_labels_ile_de_france_rail_evidence() -> None:
    from aequitas.france.schemes import procurement_screen

    tender = procurement_screen(2)
    assert "Île-de-France" in tender["evidence_label"]
    assert "rail" in tender["evidence_caveat"]
    assert "excludes Île-de-France Mobilités" in tender["evidence_caveat"]
    assert "rail" in tender["basis"]


def test_parameters_without_local_source_say_so_in_provenance() -> None:
    from aequitas.france.schemes import SOURCE_NOT_STORED, carbon_screen

    profile = parameters("france")
    for name in ("carbon", "carbon_growth", "tad_cost_benchmark"):
        assert profile[name].local_file is None
        assert profile[name].url in profile[name].download_status or (
            "https://" in profile[name].download_status
        )
    assert "FS-2025-RAPPORT%20QUINET" in profile["carbon"].download_status
    assert "local_file" not in parameters("england")["vot"].model_dump()
    car = carbon_screen("bus", 2027)
    assert {item["parameter"] for item in car["unstored_sources"]} == {"carbon", "carbon_growth"}
    assert all(item["status"] == SOURCE_NOT_STORED for item in car["unstored_sources"])
    areas = _scheme_areas(elderly_share=[0.4, 0.2, 0.2])
    national = _national(section_rows(areas, 2027))
    tad = json.loads(national["ps3"]["stats_json"])
    assert [item["parameter"] for item in tad["unstored_sources"]] == ["tad_cost_benchmark"]
    ps1 = json.loads(national["ps1"]["stats_json"])
    assert {item["parameter"] for item in ps1["unstored_sources"]} == {"carbon", "carbon_growth"}


def test_feed_supply_caps_its_duckdb_connection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import duckdb

    from aequitas.france import schemes

    seen: list[dict] = []
    real = duckdb.connect

    def connect(*, config: dict) -> duckdb.DuckDBPyConnection:
        seen.append(config)
        return real(config=config)

    path = tmp_path / "sample.zip"
    with ZipFile(path, "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type\nr,3\n")
        feed.writestr("trips.txt", "trip_id,route_id,service_id\na,r,s\n")
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,48,2\ny,48.01,2\n")
        feed.writestr("calendar_dates.txt", "service_id,date,exception_type\ns,20261202,1\n")
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_sequence,stop_id,departure_time\na,1,x,07:00:00\na,2,y,07:10:00\n",
        )
    trips, _ = read_feed(path, sample_week("2026-12-02"))
    monkeypatch.setattr(schemes.duckdb, "connect", connect)
    schemes._feed_supply(
        trips,
        pd.DataFrame({"stop_id": ["x", "y"], "iris_code": ["A", "B"]}),
        pd.DataFrame({"trip_row": [0], "annual": [1], "reference": [True]}),
        pd.DataFrame({"route_id": ["r"], "aom_id": ["123456789"]}),
        scratch=tmp_path,
    )
    assert seen and seen[0]["memory_limit"] and int(seen[0]["threads"]) >= 1
    assert seen[0]["temp_directory"].startswith(str(tmp_path))


def test_stop_visits_order_by_sequence_within_each_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aequitas.france import schemes

    monkeypatch.setattr(schemes, "STOP_VISIT_BATCH_ROWS", 2)
    path = tmp_path / "interleaved.zip"
    rows = ["trip_id,stop_sequence,stop_id,departure_time"]
    for trip in ("a", "b", "c"):
        for seq in (3, 1, 2):
            rows.append(f"{trip},{seq},s{seq},07:{seq:02d}:00")
    rows = [rows[0], *sorted(rows[1:], key=lambda row: row.split(",")[1])]
    with ZipFile(path, "w") as feed:
        feed.writestr("routes.txt", "route_id,route_type\nr,3\n")
        feed.writestr("trips.txt", "trip_id,route_id,service_id\na,r,s\nb,r,s\nc,r,s\n")
        feed.writestr(
            "stops.txt", "stop_id,stop_lat,stop_lon\ns1,48,2\ns2,48.01,2\ns3,48.02,2\n"
        )
        feed.writestr("calendar_dates.txt", "service_id,date,exception_type\ns,20261202,1\n")
        feed.writestr("stop_times.txt", "\n".join(rows) + "\n")
    trips, _ = read_feed(path, sample_week("2026-12-02"))
    for stops, seconds, first, last in zip(
        trips["stops"], trips["seconds"], trips["first_lat"], trips["last_lat"], strict=True
    ):
        assert list(stops) == ["s1", "s2", "s3"]
        assert list(seconds) == [25260, 25320, 25380]
        assert (first, last) == (48, 48.02)
    assert trips["chord_km"].tolist() == pytest.approx([2.224] * 3, abs=0.001)


def test_ademe_vehicle_and_passenger_km_have_distinct_carbon_roles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from aequitas.france import schemes

    car = {"unit": "kgCO2e/km", "kg_co2e": 0.256}
    bus = {"unit": "kgCO2e/passager.km", "kg_co2e": 0.122}
    path = tmp_path / "snapshot.json"
    path.write_text("{}")
    monkeypatch.setattr(
        schemes,
        "load_snapshot",
        lambda *_: (path, {"sha256": "fixture", "url": "https://example.test"}),
    )
    monkeypatch.setattr(
        schemes,
        "parse_ademe",
        lambda _: {"43791": car, "43739": bus, "27998": bus, "27999": bus, "28000": bus},
    )
    ademe = schemes.ademe_carbon_evidence(tmp_path / "france")
    assert ademe["factors"]["43739"]["unit"] == "kgCO2e/passager.km"
    result = schemes.carbon_screen("bus", 2027, gross_tonnes=1.5)
    assert result["gross_bus_tonnes"] == 1.5
    assert result["net_tonnes_saved_low"] is None
    assert "scope-matched" in result["unavailable"]["net_carbon_value_high_eur"]


def test_reviewed_costs_rank_intervals_and_bcr_requires_complete_streams() -> None:
    from aequitas.analytics.appraisal import AnnualInputs, Scheme
    from aequitas.france.schemes import operating_cost_band

    areas = pd.DataFrame(
        {
            "iris_code": ["a", "b"],
            "fedi_decile": [1, 2],
            "evening_isolated": [True, False],
            "urban_rural": ["rural", "rural"],
            "region": ["bretagne", "bretagne"],
            "headway_min": [30.0, 10.0],
            "scheduled_km": [100.0, 100.0],
            "baseline_boardings": [200.0, 80.0],
            "elderly_share": [0.40, 0.20],
        }
    )
    study = Scheme(
        country="france",
        scenario="ps1",
        region="all",
        urban_rural="all",
        source_title="Reviewed fixture",
        url="https://example.test/scheme",
        table_page="Costs and benefits",
        opening_year=2027,
        price_year=2022,
        years=1,
        capital_cost=100,
        residual_value=20,
        public_contract=True,
        externalities_assessed_locally=True,
        annual=AnnualInputs(
            baseline_passengers=200,
            intervention_passengers=300,
            time_saved_hours=0.1,
            local_operating_cost=650,
            local_fare_per_trip=1,
            public_tax_loss=0,
            net_tonnes_saved=0,
            net_other_external_benefits=0,
        ),
    )
    evening = study.model_copy(
        update={"scenario": "ps2", "annual": AnnualInputs(additional_vehicle_km=100)}
    )
    tad = study.model_copy(
        update={
            "scenario": "ps3",
            "annual": AnnualInputs(
                baseline_passengers=0, intervention_passengers=150, local_operating_cost=150 * 20
            ),
        }
    )
    studies = {("all", "all", "bus", row.scenario): row for row in (study, evening, tad)}

    def national(inputs: dict) -> dict:
        return {
            row["section_id"]: row
            for row in section_rows(areas, 2027, inputs)
            if row["region"] == row["urban_rural"] == "all"
        }

    rows = national(studies)
    j3 = json.loads(rows["j3"]["stats_json"])
    assert rows["j3"]["value"] == j3["annual_carbon_benefit_eur"] == 0
    assert j3["carbon_price"] == pytest.approx(256 * 1.032**2 * 112.01 / 117.47)
    ps2 = json.loads(rows["ps2"]["stats_json"])
    assert rows["ps2"]["value"] is None
    assert ps2["opex_low_eur"] == pytest.approx(operating_cost_band(100, 2027)["opex_low_eur"])
    assert ps2["opex_high_eur"] > ps2["opex_low_eur"]
    bhns = operating_cost_band(1, 2027, "bhns", network_type="with_tcsp")
    assert bhns["opex_low_eur"] == pytest.approx(4.5 * 1.1201)
    evening_all = evening.model_copy(update={"mode": "all"})
    all_rows = section_rows(areas, 2027, {("all", "all", "all", "ps2"): evening_all}, mode="all")
    multimodal_ps2 = next(
        json.loads(row["stats_json"])
        for row in all_rows
        if row["section_id"] == "ps2" and row["region"] == row["urban_rural"] == "all"
    )
    assert multimodal_ps2["added_vehicle_km"] == 100
    assert multimodal_ps2["opex_low_eur"] is None
    assert multimodal_ps2["unavailable"]["opex_low_eur"]
    assert rows["ps3"]["value"] == 3000
    ps5 = json.loads(rows["ps5"]["stats_json"])
    assert ps5["ranking"] == [
        {"section_id": "ps1", "rank_low": 1, "rank_high": 2},
        {"section_id": "ps2", "rank_low": 1, "rank_high": 2},
        {"section_id": "ps3", "rank_low": 3, "rank_high": 3},
    ]
    assert rows["j2"]["value"] is not None
    band = study.model_copy(
        update={
            "annual": study.annual.model_copy(
                update={
                    "local_operating_cost": None,
                    "additional_vehicle_km": 100,
                }
            ),
        }
    )
    studies[("all", "all", "bus", "ps1")] = band
    ranged = national(studies)["j2"]
    assert ranged["value"] is None
    bcr = json.loads(ranged["stats_json"])
    assert bcr["bcr_low"] < bcr["bcr_high"]
    missing = study.model_copy(update={"residual_value": None})
    studies[("all", "all", "bus", "ps1")] = missing
    assert national(studies)["j2"]["value"] is None


@pytest.mark.requires_data
def test_nap_65812_stop_aggregation_preserves_schedule_exclusion() -> None:
    path = Path("data/raw/france/nap_gtfs/65812.zip")
    if not path.is_file():
        pytest.skip("NAP snapshot 65812.zip is unavailable")
    trips, stops = read_feed(path, sample_week("2026-12-02"), reference_day=2)
    assert trips.attrs["excluded_reason"] == "no bus service on reference date"
    assert len(trips.attrs["route_ids"]) == 433
    assert len(stops) == 4338


def test_a7_one_added_run_serves_all_boarding_stops_and_iris() -> None:
    from aequitas.france.schemes import _a7_gap

    areas = pd.DataFrame({
        "iris_code": ["a", "b", "c"],
        "trips_per_capita": [0.0, 0.0, 0.0],
        "population": [8, 6, 2],
    })
    patterns = pd.DataFrame({
        "iris_code": ["a", "b"],
        "feed": ["nap", "nap"],
        "route_id": ["r", "r"],
        "pattern": [1, 1],
        "boardable_stops": [2, 1],
        "weekday_runs": [3, 3],
        "length_km": [10.0, 10.0],
        "uses_route_parquet": [False, False],
        "uses_stop_distances": [False, False],
    })
    gap = _a7_gap(areas, 1.0, 2027, patterns)
    assert gap["weekday_departure_gap"] == 16
    assert gap["covered_additional_vehicle_runs"] == 6
    assert gap["covered_additional_vehicle_km"] == pytest.approx(60)
    assert gap["additional_vehicle_km"] is None
    assert gap["missing_route_length_iris"] == ["c"]
    complete = _a7_gap(areas.iloc[:2], 1.0, 2027, patterns)
    assert complete["additional_vehicle_runs"] == 6
    assert complete["additional_vehicle_km"] == pytest.approx(60)


def test_naolib_busways_and_unclassified_bus_have_distinct_cost_evidence(tmp_path: Path) -> None:
    path = tmp_path / "84101.zip"
    with ZipFile(path, "w") as feed:
        feed.writestr("routes.txt", (
            "route_id,agency_id,route_type,route_desc\n"
            "FR_NAOLIB:Line:4,FR_NAOLIB:Operator:1,3,\n"
            "FR_NAOLIB:Line:5,FR_NAOLIB:Operator:1,3,\n"
            "standard,FR_NAOLIB:Operator:1,3,Bus standard\n"
            "unknown,FR_NAOLIB:Operator:1,3,\n"
        ))
        feed.writestr("trips.txt", (
            "trip_id,route_id,service_id\n"
            "t4,FR_NAOLIB:Line:4,s\nt5,FR_NAOLIB:Line:5,s\n"
            "ts,standard,s\ntu,unknown,s\n"
        ))
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,48,2\ny,48,2.01\n")
        feed.writestr("calendar_dates.txt", "service_id,date,exception_type\ns,20261202,1\n")
        feed.writestr("stop_times.txt", "trip_id,stop_sequence,stop_id,departure_time\n" + "".join(
            f"{trip},1,x,07:00:00\n{trip},2,y,07:30:00\n" for trip in ("t4", "t5", "ts", "tu")
        ))
    trips, _ = read_feed(path, sample_week("2026-12-02"), mode="all")
    # Cerema's BHNS census is self-declared and may omit lines, so a bus route
    # with no standard-bus evidence stays unclassified.
    assert trips["cost_mode"].tolist() == ["bhns", "bhns", "bus", "unclassified bus"]
    assert trips["network_type"].tolist() == ["with_tcsp"] * 4


def test_cerema_census_classifies_bhns_and_leaves_other_bus_unclassified() -> None:
    from aequitas.france.schemes import _classify_cost_routes, operating_cost_band

    routes = pd.DataFrame({
        "route_id": ["line:172", "line:1", "other", "std"],
        "agency_id": ["tisseo", "tisseo", "rural", "rural"],
        "route_type": ["3", "3", "3", "3"],
        "route_desc": ["", "", "", "Bus standard"],
    })
    out = _classify_cost_routes(routes, "81678")
    assert out["cost_mode"].tolist() == ["bhns", "unclassified bus", "unclassified bus", "bus"]
    # Tisséo runs a census BHNS, so its other buses sit in a TCSP network. Absence
    # from the census does not prove a network has no TCSP.
    assert out["network_type"].tolist() == ["with_tcsp", "with_tcsp", "unknown", "unknown"]
    band = operating_cost_band(10, 2027, "unclassified bus")
    assert band["opex_low_eur"] is None
    reason = band["unavailable"]["opex_low_eur"]
    assert "standard bus or BHNS" in reason
    assert "may omit" in reason and "cerema.fr" in reason


def test_cerema_growth_follows_network_type_for_same_standard_bus() -> None:
    from aequitas.france.schemes import operating_cost_band

    mixed = operating_cost_band(10, 2027, "bus", network_type="with_tcsp")
    bus_only = operating_cost_band(10, 2027, "bus", network_type="without_tcsp")
    unknown = operating_cost_band(10, 2027, "bus", network_type="unknown")
    assert mixed["opex_low_eur"] == pytest.approx(20 * 1.1201)
    assert bus_only["opex_low_eur"] == pytest.approx(20 * 1.1201)
    assert unknown["opex_low_eur"] == mixed["opex_low_eur"]
    for screen, growth in ((mixed, 0.019), (bus_only, 0.013)):
        high = screen["cerema_growth_sensitivity"]
        assert high["opex_low_eur"] == pytest.approx(20 * 1.1201 * (1 + growth)**12)
    sensitivity = unknown["cerema_growth_sensitivity"]
    assert sensitivity["opex_low_eur"] is None
    assert "TCSP" in sensitivity["unavailable"]["opex_low_eur"]


def test_bus_only_view_uses_reviewed_bhns_rate_when_route_evidence_is_present() -> None:
    from aequitas.france.schemes import _a7_gap, operating_cost_band

    areas = pd.DataFrame({
        "iris_code": ["a"], "trips_per_capita": [0.0], "population": [4],
        "headway_min": [20.0], "scheduled_km": [10.0], "baseline_boardings": [None],
        "region": ["bretagne"],
    })
    patterns = pd.DataFrame({
        "iris_code": ["a"], "feed": ["84101"], "route_id": ["FR_NAOLIB:Line:5"],
        "pattern": [1], "boardable_stops": [1], "weekday_runs": [1], "length_km": [10.0],
        "cost_mode": ["bhns"], "network_type": ["with_tcsp"],
        "uses_route_parquet": [False], "uses_stop_distances": [True],
    })
    modal = patterns.assign(scheduled_km=10.0, untraced_run_share=0.0)
    ps1 = frequency_screen(areas, 10, 2027, mode="bus", modal_supply=modal)
    gap = _a7_gap(areas, 1.0, 2027, patterns, mode="bus")
    assert ps1["opex_low_eur"] == operating_cost_band(10, 2027, "bhns", network_type="with_tcsp")[
        "opex_low_eur"
    ]
    assert gap["opex_low_eur"] == operating_cost_band(40, 2027, "bhns", network_type="with_tcsp")[
        "opex_low_eur"
    ]


@pytest.mark.parametrize("mode", ["bus", "all"])
def test_a7_unknown_service_does_not_turn_observed_zero_gap_into_full_zero(mode: str) -> None:
    from aequitas.france.schemes import _a7_gap

    areas = pd.DataFrame({
        "iris_code": ["120260000", "121200000"],
        "trips_per_capita": [0.2, None],
        "population": [100, 100],
    })
    gap = _a7_gap(areas, 0.1, 2027, mode=mode)
    for field in ("weekday_departure_gap", "opex_low_eur", "opex_high_eur"):
        assert gap[field] is None
        assert "unknown" in gap["unavailable"][field].lower()
    assert gap["covered_opex_low_eur"] == gap["covered_opex_high_eur"] == 0
    assert gap["complete_cost_scope"] is False
    assert gap["partial_observed_weekday_departure_gap"] == 0.0
    assert (gap["n_scored"], gap["n_unscored"]) == (1, 1)


@pytest.mark.parametrize("mode", ["bus", "all"])
@pytest.mark.parametrize(("populations", "reason"), [
    ([None, 100], "unknown"), ([0, 0], "positive population"),
])
def test_a7_without_scored_iris_has_no_observed_gap(
    mode: str, populations: list[int | None], reason: str,
) -> None:
    from aequitas.france.schemes import _a7_gap

    areas = pd.DataFrame({
        "iris_code": ["120260000", "121200000"],
        "trips_per_capita": [0.2, None],
        "population": pd.array(populations, dtype="Int64"),
    })
    gap = _a7_gap(areas, 0.1, 2027, mode=mode)
    assert (gap["n_scored"], gap["n_unscored"]) == (0, 2)
    for field in (
        "weekday_departure_gap", "partial_observed_weekday_departure_gap",
        "opex_low_eur", "opex_high_eur", "covered_opex_low_eur", "covered_opex_high_eur",
    ):
        assert gap[field] is None
        assert reason in gap["unavailable"][field].lower()


@pytest.mark.parametrize("priced_bus", [False, True])
def test_a7_priced_figures_exclude_traced_but_unpriced_patterns(priced_bus: bool) -> None:
    from aequitas.api.services.section_evidence import field_states
    from aequitas.france.schemes import _a7_gap

    areas = pd.DataFrame({"iris_code": ["a"], "trips_per_capita": [0.0], "population": [4]})
    patterns = pd.DataFrame({
        "iris_code": ["a", "a"], "feed": ["nap", "nap"], "route_id": ["rail", "bus"],
        "pattern": [1, 1], "boardable_stops": [1, 1], "weekday_runs": [1, 1],
        "length_km": [10.0, 5.0],
        "cost_mode": ["GTFS route type 2", "bus" if priced_bus else "unclassified bus"],
        "network_type": ["unknown", "without_tcsp" if priced_bus else "unknown"],
        "uses_route_parquet": [True, False], "uses_stop_distances": [False, False],
    })
    gap = _a7_gap(areas, 1.0, 2027, patterns, mode="all")
    assert gap["weekday_departure_gap"] == 4
    assert gap["covered_weekday_departure_gap"] == (2 if priced_bus else None)
    assert gap["covered_additional_vehicle_runs"] == (2 if priced_bus else None)
    assert gap["covered_additional_vehicle_km"] == (10 if priced_bus else None)
    assert gap["priced_iris_using_route_parquet"] == 0
    assert gap["opex_low_eur"] is None
    assert field_states(gap)["/covered_weekday_departure_gap"].state == (
        "partial" if priced_bus else "null"
    )


def test_ps1_partial_tram_distance_and_band_have_partial_field_names_and_states() -> None:
    from aequitas.api.services.section_evidence import field_states

    scope = pd.DataFrame({
        "iris_code": ["a"], "headway_min": [20.0], "scheduled_km": [100.0],
        "untraced_run_share": [1.0], "baseline_boardings": [None], "region": ["bretagne"],
    })
    modal = pd.DataFrame({
        "iris_code": ["a", "a"], "cost_mode": ["tram", "tram"],
        "network_type": ["with_tcsp", "with_tcsp"],
        "scheduled_km": [100.0, None], "untraced_run_share": [0.0, 1.0],
    })
    screen = frequency_screen(scope, 10, 2027, mode="all", modal_supply=modal)
    assert screen["added_vehicle_km"] is None
    assert screen["partial_added_vehicle_km"] == 100
    tram = screen["costs_by_mode"]["tram"]
    assert tram["vehicle_km"] is None
    assert tram["opex_low_eur"] is None
    assert tram["partial_vehicle_km"] == 100
    assert tram["partial_opex_low_eur"] > 0
    fields = field_states(screen)
    assert fields["/partial_added_vehicle_km"].state == "partial"
    assert fields["/costs_by_mode/tram/partial_opex_eur"].state == "partial"


def test_ps1_excluded_schedule_keeps_modal_cost_and_distance_partial() -> None:
    from aequitas.api.services.section_evidence import field_states

    scope = pd.DataFrame({
        "iris_code": ["a"], "headway_min": [20.0], "scheduled_km": [100.0],
        "excluded_schedule": [True], "baseline_boardings": [None], "region": ["bretagne"],
    })
    modal = pd.DataFrame({
        "iris_code": ["a"], "cost_mode": ["tram"], "network_type": ["with_tcsp"],
        "scheduled_km": [100.0], "untraced_run_share": [0.0],
    })
    screen = frequency_screen(scope, 10, 2027, mode="all", modal_supply=modal)
    fields = field_states(screen)
    assert "excluded" in fields["/added_vehicle_km"].reason
    assert fields["/costs_by_mode/tram/vehicle_km"].state == "null"
    assert fields["/costs_by_mode/tram/opex_eur"].state == "null"
    partial_range = fields["/costs_by_mode/tram/partial_opex_eur"]
    assert partial_range.state == "partial"
    assert "excluded" in partial_range.reason


def test_ps1_unclassified_bus_km_are_observed_but_cannot_be_priced() -> None:
    scope = pd.DataFrame({
        "iris_code": ["a"], "headway_min": [20.0], "scheduled_km": [100.0],
        "baseline_boardings": [None], "region": ["bretagne"],
    })
    modal = pd.DataFrame({
        "iris_code": ["a"], "cost_mode": ["unclassified bus"], "network_type": ["with_tcsp"],
        "scheduled_km": [100.0], "untraced_run_share": [0.0],
    })
    result = frequency_screen(scope, 10, 2027, mode="all", modal_supply=modal)
    assert result["added_bus_km"] == 100
    assert result["opex_low_eur"] is None
    bus = result["costs_by_mode"]["unclassified bus"]
    assert "classification" in bus["unavailable"]["opex_low_eur"]


def test_a7_partial_priced_tram_when_another_iris_has_no_observed_service() -> None:
    from aequitas.api.services.section_evidence import field_states
    from aequitas.france.schemes import _a7_gap

    areas = pd.DataFrame({
        "iris_code": ["a", "b"], "trips_per_capita": [0.0, None], "population": [4, 8],
    })
    patterns = pd.DataFrame({
        "iris_code": ["a"], "feed": ["nap"], "route_id": ["tram"], "pattern": [1],
        "boardable_stops": [1], "weekday_runs": [1], "length_km": [10.0],
        "cost_mode": ["tram"], "network_type": ["with_tcsp"],
        "uses_route_parquet": [False], "uses_stop_distances": [True],
    })
    gap = _a7_gap(areas, 1.0, 2027, patterns, mode="all")
    fields = field_states(gap)
    assert fields["/weekday_departure_gap"].state == "null"
    assert fields["/covered_weekday_departure_gap"].state == "partial"
    assert fields["/costs_by_mode/tram/opex_eur"].state == "null"
    assert fields["/costs_by_mode/tram/partial_opex_eur"].state == "partial"


def test_scheme_route_fallback_checks_network_fingerprint_and_generation(tmp_path: Path) -> None:
    from aequitas.france import network
    from aequitas.france.schemes import read_route_lengths

    geometry = pd.DataFrame({
        "feed": ["nap"], "route_id": ["nap:r"], "length_km": [4.0], "length_source": ["shapes"],
    })
    tables = network.NetworkTables(geometry, pd.DataFrame(), pd.DataFrame(), {})
    paths = network.write_route_tables(tables, tmp_path, mode="all", fingerprint="current")
    assert read_route_lengths(tmp_path / "france", "all", "stale") == {}
    assert read_route_lengths(tmp_path / "france", "all", None) == {}
    valid = read_route_lengths(tmp_path / "france", "all", "current")
    assert valid["nap"].loc["r", "length_km"] == 4
    geometry.assign(length_km=100).to_parquet(paths["route_geometries"])
    assert read_route_lengths(tmp_path / "france", "all", "current") == {}


TCU_FILE = "open-data-tcu-dataenq.csv"
BHNS_HEADER = (
    "census_col,agglomeration,census_line,feed,route_id,route_short_name,route_long_name,"
    "evidence\n"
)
NO_BHNS = pd.DataFrame(columns=["agglomeration", "census_line", "feed", "route_id"])


def _other_network() -> pd.DataFrame:
    return _utpf({"network": "Other", "aom_siren": "999999999", "trips_k": 1,
                  "km_produced_k": 1})


def _bhns(*rows: tuple[str, str]) -> pd.DataFrame:
    return pd.DataFrame(
        [{"agglomeration": a, "census_line": line, "feed": "1", "route_id": line}
         for a, line in rows]
    )


def _utpf(*rows: dict) -> pd.DataFrame:
    """Networks shaped like ``load_utpf`` output."""
    base = {
        "aom_siren": pd.NA, "aom_reason": pd.NA, "modes": "bus_only", "not_in_panel": False,
        "page": "38-39", "value_reason": pd.NA, "utpf_class": 3,
    }
    frame = pd.DataFrame([{**base, **row} for row in rows])
    for col in ("trips_k", "km_produced_k"):
        frame[col] = pd.to_numeric(frame[col]).astype("Float64")
    frame["bus_only"] = frame["modes"].eq("bus_only")
    return frame


def _local_outturn(*rows: dict) -> pd.DataFrame:
    columns = ["aom_id", "year", "boardings", "vehicle_km", "source_file", "page", "scope",
               "method", "source_url"]
    return pd.DataFrame(list(rows), columns=columns)


def _utpf_case() -> tuple[pd.DataFrame, pd.DataFrame]:
    utpf = _utpf(
        {"network": "Bus Town", "aom_siren": "111111111", "trips_k": 0.22, "km_produced_k": 0.11},
        {"network": "Nowhere", "aom_reason": "crosswalk reason X", "trips_k": 5,
         "km_produced_k": 5},
        {"network": "Shared One", "aom_siren": "222222222", "trips_k": 1, "km_produced_k": 1},
        {"network": "Shared Two", "aom_siren": "222222222", "trips_k": 1, "km_produced_k": 1},
        {"network": "Italic", "aom_siren": "333333333", "trips_k": 1, "km_produced_k": 1,
         "not_in_panel": True},
        {"network": "Blank", "aom_siren": "444444444", "trips_k": None, "km_produced_k": 1,
         "value_reason": "trips_k: printed 'ns' on p.40-41"},
    )
    local = _local_outturn(
        {"aom_id": "111111111", "year": 2016, "boardings": 999.0, "vehicle_km": 120.0,
         "source_file": TCU_FILE, "page": "enq_id=33", "scope": BUS_DEADHEAD_SCOPE,
         "method": "TCU", "source_url": "https://example.test/tcu.csv"},
    )
    return utpf, local


def test_calibrate_uses_utpf_2023_central() -> None:
    from aequitas.france.schemes import central_outturn, outturn_provenance

    utpf, local = _utpf_case()
    central, tcu, unmatched = central_outturn(
        utpf, local, "https://example.test/utpf.pdf", bhns_routes=NO_BHNS,
    )
    rows = central.set_index("aom_id")
    town = rows.loc["111111111"]
    assert town["year"] == 2023
    assert (town["boardings"], town["vehicle_km"]) == pytest.approx((220.0, 110.0))
    assert town["scope"] == BUS_DEADHEAD_SCOPE
    assert town["source_file"].endswith("utpf2025_chiffres_cles_2023.pdf")
    assert town["page"] == "pp. 38-39"
    assert town["source_url"] == "https://example.test/utpf.pdf"
    # TCU 2016 never enters central demand.
    assert TCU_FILE not in set(central["source_file"])
    assert tcu["aom_id"].tolist() == ["111111111"]
    # No SIREN: listed with its crosswalk reason, never dropped silently.
    assert unmatched == [{"network": "Nowhere", "aom_reason": "crosswalk reason X",
                          "page": "pp. 38-39"}]

    supply = pd.DataFrame({
        "aom_id": ["111111111", "111111111", "222222222", "333333333", "444444444"],
        "iris_code": ["1", "2", "3", "4", "5"],
        "scheduled_km": [60.0, 40.0, 50.0, 50.0, 50.0],
    })
    allocated, report = calibrate_outturn(supply, central)
    # Bus-only, deadhead-inclusive km: boardings follow the scheduled share; the
    # deadhead band only gates the 100/110 scope check.
    assert allocated["baseline_boardings"].iloc[:2].tolist() == pytest.approx([132, 88])
    assert allocated["calibrated_km"].iloc[:2].tolist() == pytest.approx([60, 40])
    assert allocated["baseline_boardings"].iloc[2:].isna().all()
    by_aom = report.set_index("aom_id")
    assert pd.isna(by_aom.loc["111111111", "calibration_reason"])
    assert "Shared One" in by_aom.loc["222222222", "calibration_reason"]
    assert "Shared Two" in by_aom.loc["222222222", "calibration_reason"]
    assert "N.S." in by_aom.loc["333333333", "calibration_reason"]
    assert "printed 'ns'" in by_aom.loc["444444444", "calibration_reason"]
    # Depth: every uncalibrated AOM carries a field-level reason.
    assert report.loc[report["calibration_factor"].isna(), "calibration_reason"].notna().all()
    provenance = outturn_provenance(report)
    assert provenance["111111111"]["year"] == 2023
    assert provenance["111111111"]["includes_deadhead"] is True
    json.dumps(provenance, allow_nan=False)


def test_multimodal_without_split_null_with_reason() -> None:
    from aequitas.france.schemes import OUTTURN_SCOPE, central_outturn

    utpf = _utpf(
        {"network": "Tram City", "aom_siren": "555555555", "trips_k": 10, "km_produced_k": 1,
         "modes": "tcsp"},
        {"network": "Split City", "aom_siren": "666666666", "trips_k": 10, "km_produced_k": 1,
         "modes": "tcsp"},
    )
    local = _local_outturn(
        {"aom_id": "666666666", "year": 2024, "boardings": 300.0, "vehicle_km": 100.0,
         "source_file": "aom_reports/split.pdf", "page": "p. 4", "scope": OUTTURN_SCOPE,
         "method": "operator report", "source_url": "https://example.test/split.pdf"},
    )
    central, _, _ = central_outturn(
        utpf, local, "https://example.test/utpf.pdf", bhns_routes=NO_BHNS,
    )
    supply = pd.DataFrame({
        "aom_id": ["555555555", "555555555", "666666666"],
        "iris_code": ["1", "2", "3"],
        "scheduled_km": [60.0, 40.0, 100.0],
    })
    allocated, report = calibrate_outturn(supply, central)
    rows = report.set_index("aom_id")
    # All-mode keeps the per-network UTPF reason after the network deadhead reason.
    _, all_modes = calibrate_outturn(supply, central, mode="all")
    all_reason = all_modes.set_index("aom_id").loc["555555555", "calibration_reason"]
    assert "deadhead" in all_reason
    assert "Tram City" in all_reason
    assert "Needs a cited bus split" in all_reason
    # The reason mirrors the printed TCSP icon; it claims no mode list.
    tram_reason = central.set_index("aom_id").loc["555555555", "scope_reason"]
    assert "TCSP icon" in tram_reason
    assert "tram, metro or BHNS" not in tram_reason
    # No bus split: nothing is apportioned, the reason says why.
    assert allocated.loc[allocated["aom_id"].eq("555555555"), "baseline_boardings"].isna().all()
    assert pd.isna(rows.loc["555555555", "calibration_factor"])
    assert pd.isna(rows.loc["555555555", "coverage_ratio"])
    assert "bus split" in rows.loc["555555555", "calibration_reason"]
    assert "Tram City" in rows.loc["555555555", "calibration_reason"]
    # A cited bus split (operator report) replaces the multimodal UTPF total.
    assert rows.loc["666666666", "scope"] == OUTTURN_SCOPE
    assert rows.loc["666666666", "year"] == 2024
    split = allocated.loc[allocated["aom_id"].eq("666666666"), "baseline_boardings"]
    assert split.item() == pytest.approx(300.0)


def test_tcu_2016_sensitivity_column() -> None:
    from aequitas.france.schemes import add_tcu_2016_sensitivity, central_outturn

    utpf, local = _utpf_case()
    central, tcu, _ = central_outturn(
        utpf, local, "https://example.test/utpf.pdf", bhns_routes=NO_BHNS,
    )
    supply = pd.DataFrame({
        "aom_id": ["111111111", "111111111", "222222222"],
        "iris_code": ["1", "2", "3"],
        "scheduled_km": [60.0, 40.0, 50.0],
    })
    allocated, report = calibrate_outturn(supply, central)
    before = report.copy()
    report = add_tcu_2016_sensitivity(report, supply, tcu)
    rows = report.set_index("aom_id")
    town = rows.loc["111111111"]
    assert town["tcu_2016_year"] == 2016
    assert town["tcu_2016_boardings"] == pytest.approx(999.0)
    assert town["tcu_2016_raw_implied_boardings"] == pytest.approx(999.0)
    assert pd.isna(town["tcu_2016_calibration_reason"])
    # The sensitivity never moves the central calibration.
    pd.testing.assert_frame_equal(report[before.columns], before)
    assert allocated["baseline_boardings"].iloc[:2].tolist() == pytest.approx([132, 88])
    # An AOM missing from TCU 2016 has a null sensitivity with a reason.
    shared = rows.loc["222222222"]
    assert pd.isna(shared["tcu_2016_raw_implied_boardings"])
    assert "TCU 2016" in shared["tcu_2016_calibration_reason"]
    missing = report["tcu_2016_raw_implied_boardings"].isna()
    assert report.loc[missing, "tcu_2016_calibration_reason"].notna().all()


def test_tcu_2016_only_aom_keeps_its_validation_row() -> None:
    from aequitas.france.schemes import add_tcu_2016_sensitivity, central_outturn

    utpf, local = _utpf_case()
    local = pd.concat([local, _local_outturn(
        {"aom_id": "777777777", "year": 2016, "boardings": 500.0, "vehicle_km": 250.0,
         "source_file": TCU_FILE, "page": "enq_id=77", "scope": BUS_DEADHEAD_SCOPE,
         "method": "TCU", "source_url": "https://example.test/tcu.csv"},
    )], ignore_index=True)
    central, tcu, _ = central_outturn(
        utpf, local, "https://example.test/utpf.pdf", bhns_routes=NO_BHNS,
    )
    assert "777777777" not in set(central["aom_id"])
    supply = pd.DataFrame({
        "aom_id": ["111111111", "111111111", "222222222"],
        "iris_code": ["1", "2", "3"],
        "scheduled_km": [60.0, 40.0, 50.0],
    })
    _, report = calibrate_outturn(supply, central)
    before = report.copy()
    out = add_tcu_2016_sensitivity(report, supply, tcu)
    # AOMs already present keep every value and their order (a null year row
    # turns the int year column to float; the values are unchanged).
    pd.testing.assert_frame_equal(
        out.iloc[: len(before)][before.columns], before, check_dtype=False,
    )
    assert out["aom_id"].is_unique
    # A TCU-only AOM stays, with its sensitivity values.
    row = out.set_index("aom_id").loc["777777777"]
    assert row["tcu_2016_year"] == 2016
    assert row["tcu_2016_boardings"] == pytest.approx(500.0)
    assert row["tcu_2016_vehicle_km"] == pytest.approx(250.0)
    # Central UTPF fields are null, with a field-level reason.
    for field in ("year", "boardings", "vehicle_km", "source_file", "calibration_factor",
                  "raw_implied_boardings", "rate_basis"):
        assert pd.isna(row[field]), field
    for field in ("calibration_reason", "outturn_reason"):
        assert "No UTPF 2023 network" in row[field]
    assert TCU_FILE not in set(out["source_file"].dropna())


def _receipts(directory: Path, *names: str) -> None:
    lines = []
    for name in names:
        path = directory / name
        path.write_text(f"fixture {name}")
        lines.append(
            f"2026-12-04T12:00:00Z {hashlib.sha256(path.read_bytes()).hexdigest()} "
            f"{path.stat().st_size} {name} https://example.test/{name}\n"
        )
    (directory / "SOURCES.txt").write_text("".join(lines))


def test_tcu_2016_row_behind_a_newer_aom_report_reaches_the_sensitivity(tmp_path: Path) -> None:
    from aequitas.france.schemes import add_tcu_2016_sensitivity, central_outturn, read_outturn

    raw, processed = tmp_path / "raw", tmp_path / "processed"
    raw.mkdir()
    processed.mkdir()
    _receipts(raw, TCU_FILE, "report.pdf")
    (processed / "aom_outturn.csv").write_text(
        "aom,year,voyages,veh_km,source_file,page,scope\n"
        f"200054807,2016,999,110,{TCU_FILE},enq_id=33,{BUS_DEADHEAD_SCOPE}\n"
        "200054807,2024,300,100,report.pdf,p. 14,urban_regular_bus_commercial\n"
    )
    local, _ = read_outturn(raw, processed)
    central, tcu, _ = central_outturn(
        _other_network(), local, "https://example.test/utpf.pdf", bhns_routes=NO_BHNS,
    )
    assert central.set_index("aom_id").loc["200054807", "year"] == 2024
    assert tcu.set_index("aom_id").loc["200054807", "year"] == 2016
    supply = pd.DataFrame({"aom_id": ["200054807"], "iris_code": ["1"], "scheduled_km": [100.0]})
    _, report = calibrate_outturn(supply, central)
    row = add_tcu_2016_sensitivity(report, supply, tcu).set_index("aom_id").loc["200054807"]
    assert row["tcu_2016_boardings"] == pytest.approx(999.0)
    assert row["tcu_2016_calibration_reason"] != "AOM not reported in Cerema TCU 2016."


def test_tcu_2016_reason_is_true_when_upstream_kept_only_the_aom_report() -> None:
    from aequitas.france.schemes import OUTTURN_SCOPE, add_tcu_2016_sensitivity, central_outturn

    local = _local_outturn(
        {"aom_id": "200054807", "year": 2024, "boardings": 300.0, "vehicle_km": 100.0,
         "source_file": "report.pdf", "page": "p. 14", "scope": OUTTURN_SCOPE,
         "method": "AOM report", "source_url": "https://example.test/report.pdf"},
        {"aom_id": "111111111", "year": 2016, "boardings": 99.0, "vehicle_km": 110.0,
         "source_file": TCU_FILE, "page": "enq_id=33", "scope": BUS_DEADHEAD_SCOPE,
         "method": "TCU", "source_url": "https://example.test/tcu.csv"},
    )
    central, tcu, _ = central_outturn(
        _other_network(), local, "https://example.test/utpf.pdf", bhns_routes=NO_BHNS,
    )
    supply = pd.DataFrame({
        "aom_id": ["200054807", "111111111", "222222222"], "iris_code": ["1", "2", "3"],
        "scheduled_km": [100.0, 100.0, 100.0],
    })
    _, report = calibrate_outturn(supply, central)
    rows = add_tcu_2016_sensitivity(report, supply, tcu).set_index("aom_id")
    reported = rows.loc["200054807"]
    assert pd.isna(reported["tcu_2016_boardings"])
    # TCU 2016 membership is not checked: claim neither "not reported" nor "dropped".
    reason = reported["tcu_2016_calibration_reason"]
    assert reason != "AOM not reported in Cerema TCU 2016."
    assert "not checked" in reason and "dropped" not in reason
    # An AOM with no row of any kind is still "not reported".
    assert rows.loc["222222222", "tcu_2016_calibration_reason"] == (
        "AOM not reported in Cerema TCU 2016."
    )


def test_tcu_2016_reason_for_report_only_aom_holds_once_tcu_report_pairs_exist() -> None:
    from aequitas.france.schemes import OUTTURN_SCOPE, add_tcu_2016_sensitivity, central_outturn

    report_row = {"year": 2024, "boardings": 300.0, "vehicle_km": 100.0,
                  "source_file": "report.pdf", "page": "p. 14", "scope": OUTTURN_SCOPE,
                  "method": "AOM report", "source_url": "https://example.test/report.pdf"}
    local = _local_outturn(
        {"aom_id": "200054807", **report_row},
        {"aom_id": "111111111", **report_row},
        {"aom_id": "111111111", "year": 2016, "boardings": 99.0, "vehicle_km": 110.0,
         "source_file": TCU_FILE, "page": "enq_id=33", "scope": BUS_DEADHEAD_SCOPE,
         "method": "TCU", "source_url": "https://example.test/tcu.csv"},
    )
    central, tcu, _ = central_outturn(
        _other_network(), local, "https://example.test/utpf.pdf", bhns_routes=NO_BHNS,
    )
    supply = pd.DataFrame({
        "aom_id": ["200054807", "111111111"], "iris_code": ["1", "2"],
        "scheduled_km": [100.0, 100.0],
    })
    _, report = calibrate_outturn(supply, central)
    rows = add_tcu_2016_sensitivity(report, supply, tcu).set_index("aom_id")
    assert rows.loc["111111111", "tcu_2016_boardings"] == pytest.approx(99.0)
    assert pd.isna(rows.loc["200054807", "tcu_2016_boardings"])
    reason = rows.loc["200054807", "tcu_2016_calibration_reason"]
    assert reason != "AOM not reported in Cerema TCU 2016."
    assert "not checked" in reason


def test_usable_bus_only_utpf_row_outranks_a_commercial_aom_report() -> None:
    from aequitas.france.schemes import OUTTURN_SCOPE, central_outturn

    utpf = _utpf({"network": "Bus Town", "aom_siren": "111111111", "trips_k": 0.22,
                  "km_produced_k": 0.11})
    local = _local_outturn(
        {"aom_id": "111111111", "year": 2024, "boardings": 300.0, "vehicle_km": 100.0,
         "source_file": "report.pdf", "page": "p. 4", "scope": OUTTURN_SCOPE,
         "method": "AOM report", "source_url": "https://example.test/report.pdf"},
    )
    central, _, _ = central_outturn(
        utpf, local, "https://example.test/utpf.pdf", bhns_routes=NO_BHNS,
    )
    row = central.set_index("aom_id").loc["111111111"]
    assert row["year"] == 2023
    assert row["scope"] == BUS_DEADHEAD_SCOPE
    assert row["boardings"] == pytest.approx(220.0)


@pytest.mark.parametrize(("network", "agglomeration"), [
    ("Metz", "Metz"),
    ("Rochelle (La)", "La Rochelle"),
    ("Chalon s/Saône", "Chalon-sur-Saône"),
    ("Antibes", "Antibes / Sophia Antipolis"),
    ("Clermont-Ferrand", "Clermont Ferrand"),
])
def test_bus_only_needs_no_tcsp_icon_and_no_census_bhns_line(
    network: str, agglomeration: str,
) -> None:
    from aequitas.france.schemes import NETWORK_DEADHEAD_SCOPE, central_outturn

    utpf = _utpf(
        {"network": network, "aom_siren": "777777777", "trips_k": 1, "km_produced_k": 1},
        {"network": "Plain Town", "aom_siren": "888888888", "trips_k": 1, "km_produced_k": 1},
    )
    central, _, _ = central_outturn(
        utpf, _local_outturn(), "https://example.test/utpf.pdf",
        bhns_routes=_bhns((agglomeration, "Line X"), ("Elsewhere", "Line Y")),
    )
    rows = central.set_index("aom_id")
    census = rows.loc["777777777"]
    assert census["scope"] == NETWORK_DEADHEAD_SCOPE
    assert "Line X" in census["scope_reason"]
    assert "bhns_routes.csv" in census["scope_reason"]
    assert rows.loc["888888888", "scope"] == BUS_DEADHEAD_SCOPE
    assert pd.isna(rows.loc["888888888", "scope_reason"])


def test_build_reads_the_bhns_census_crosswalk(tmp_path: Path) -> None:
    from aequitas.france.schemes import read_bhns_routes

    folder = tmp_path / "schemes"
    folder.mkdir()
    (folder / "bhns_routes.csv").write_text(
        BHNS_HEADER + "4,Metz,Mettis A,1,A,A,Long,evidence\n"
    )
    routes = read_bhns_routes(folder)
    assert routes[["agglomeration", "census_line"]].values.tolist() == [["Metz", "Mettis A"]]
    (folder / "bhns_routes.csv").write_text("agglomeration\nMetz\n")
    with pytest.raises(ValueError, match="bhns_routes.csv"):
        read_bhns_routes(folder)


@pytest.mark.parametrize("mode", ["bus", "all"])
def test_build_passes_bus_factor(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    from aequitas.france import schemes

    seen: list[object] = []
    original = schemes.frequency_screen

    def spy(*args: object, **kwargs: object) -> dict:
        seen.append(kwargs.get("bus_factor"))
        return original(*args, **kwargs)

    monkeypatch.setattr(schemes, "frequency_screen", spy)
    schemes.section_rows(_scheme_areas(), 2027, mode=mode)
    assert seen
    if mode == "all":
        assert all(factor is None for factor in seen)
        return
    cited = parameters("france")["bus_vehicle_km_factor"]
    for factor in seen:
        assert factor is not None
        assert factor.kg_co2e_per_vehicle_km == cited.value
        assert factor.url == cited.url
