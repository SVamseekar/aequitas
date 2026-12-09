"""FR-04: verifier recomputation of the per-AOM UTPF 2023 calibration rate.

rate = UTPF 2023 trips / scheduled commercial bus-km from raw GTFS.
"""

from __future__ import annotations

import csv
import io
from datetime import date
from pathlib import Path
from zipfile import ZipFile

import pandas as pd
import pytest
from pyproj import Geod

from aequitas.france.utpf import CROSSWALK_COLUMNS, NETWORK_COLUMNS, load_utpf
from aequitas.verify.france import null_reasons
from aequitas.verify.france.a7 import annual_scheduled_bus_km
from aequitas.verify.france.policy import utpf_calibration

BAND = (0.084, 0.2277)
YEAR_2023 = (date(2023, 1, 1), date(2023, 12, 31))
STOP_A = (49.0, 2.0)
STOP_B = (49.0, 2.1)


def _network(name: str, trips_k: str, km_k: str, modes: str, reason: str = "") -> dict[str, str]:
    row = dict.fromkeys(NETWORK_COLUMNS, "")
    row.update(
        network=name, utpf_class="2", population_k="100", km_produced_k=km_k,
        trips_k=trips_k, fleet="50", revenue_k_eur="1000", opex_k_eur="5000", modes=modes,
        trips_from_ticketing="true", not_in_panel="false", in_class_total="true",
        page="28-29", value_reason=reason,
    )
    return row


def _aom(name: str, siren: str, reason: str = "") -> dict[str, str]:
    row = dict.fromkeys(CROSSWALK_COLUMNS, "")
    row.update(network=name, aom_siren=siren, aom_name=f"AOM {name}" if siren else "",
               match_method="principal_commune", aom_reason=reason)
    return row


def _write(path: Path, rows: list[dict[str, str]], columns: tuple[str, ...]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(columns))
        writer.writeheader()
        writer.writerows(rows)


@pytest.fixture
def utpf(tmp_path: Path) -> pd.DataFrame:
    folder = tmp_path / "schemes" / "utpf"
    folder.mkdir(parents=True)
    nets = [
        _network("Busville", "1000", "500", "bus_only"),
        _network("Tramcity", "9000", "3000", "tcsp"),
        _network("Nowhere", "200", "100", "bus_only"),
        _network("Gapton", "", "100", "bus_only", "trips_k: printed 'ns' on p.28-29"),
    ]
    xw = [
        _aom("Busville", "200000001"),
        _aom("Tramcity", "200000002"),
        _aom("Nowhere", "", "town matches no Cerema 2026 AOM"),
        _aom("Gapton", "200000004"),
    ]
    _write(folder / "utpf_2023_networks.csv", nets, NETWORK_COLUMNS)
    _write(folder / "network_aom.csv", xw, CROSSWALK_COLUMNS)
    return load_utpf(tmp_path)


def _csv(rows: list[list[str]]) -> str:
    out = io.StringIO()
    csv.writer(out).writerows(rows)
    return out.getvalue()


CALENDAR_HEADER = ["service_id", "monday", "tuesday", "wednesday", "thursday", "friday",
                   "saturday", "sunday", "start_date", "end_date"]


def _feed(path: Path, route_type: int = 3, **overrides: list[list[str]]) -> Path:
    """One route, one two-stop trip, running every Monday of 2023 (52 days).

    ``overrides`` adds or replaces GTFS members, keyed by name without ".txt".
    """
    files = {
        "agency": [["agency_id", "agency_name"], ["A", "Op"]],
        "routes": [["route_id", "agency_id", "route_type"], ["R1", "A", str(route_type)]],
        "stops": [
            ["stop_id", "stop_lat", "stop_lon"],
            ["S1", str(STOP_A[0]), str(STOP_A[1])], ["S2", str(STOP_B[0]), str(STOP_B[1])],
        ],
        "trips": [["route_id", "service_id", "trip_id"], ["R1", "MON", "T1"]],
        "stop_times": [
            ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"],
            ["T1", "08:00:00", "08:00:00", "S1", "1"], ["T1", "08:15:00", "08:15:00", "S2", "2"],
        ],
        "calendar": [
            CALENDAR_HEADER, ["MON", "1", "0", "0", "0", "0", "0", "0", "20230101", "20231231"],
        ],
    } | overrides
    with ZipFile(path, "w") as z:
        for name, rows in files.items():
            z.writestr(f"{name}.txt", _csv(rows))
    return path


def _leg_km() -> float:
    _, _, metres = Geod(ellps="GRS80").inv(STOP_A[1], STOP_A[0], STOP_B[1], STOP_B[0])
    return metres / 1000


def _row(table: pd.DataFrame, siren: str) -> pd.Series:
    return table.set_index("aom_siren").loc[siren]


def _assert_depth(table: pd.DataFrame) -> None:
    """Every rate is a value or null with a field-level reason; same for TCU 2016."""
    for col in ("rate", "tcu_2016_rate"):
        null = table[col].isna()
        assert table.loc[null, f"{col}_reason"].notna().all()
        assert table.loc[~null, f"{col}_reason"].isna().all()


def test_raw_gtfs_annual_bus_km(tmp_path: Path) -> None:
    km, reason = annual_scheduled_bus_km([_feed(tmp_path / "f.zip")], YEAR_2023)
    assert reason is None
    assert km == pytest.approx(52 * _leg_km(), rel=1e-3)


def test_raw_gtfs_window_outside_calendar_is_null(tmp_path: Path) -> None:
    km, reason = annual_scheduled_bus_km(
        [_feed(tmp_path / "f.zip")], (date(2023, 6, 1), date(2024, 5, 31))
    )
    assert km is None
    assert reason == null_reasons.UTPF_GTFS_WINDOW


def test_raw_gtfs_tram_route_is_not_bus_km(tmp_path: Path) -> None:
    km, reason = annual_scheduled_bus_km([_feed(tmp_path / "f.zip", route_type=0)], YEAR_2023)
    assert km is None
    assert reason == null_reasons.UTPF_GTFS_NO_BUS


def test_bus_only_network_rate_from_utpf(utpf: pd.DataFrame, tmp_path: Path) -> None:
    gtfs_km, _ = annual_scheduled_bus_km([_feed(tmp_path / "f.zip")], YEAR_2023)
    assert gtfs_km is not None
    # Scale the UTPF km so the implied deadhead share is 15%, inside the band.
    nets = utpf.copy()
    nets.loc[nets["network"].eq("Busville"), "km_produced_k"] = gtfs_km / 0.85 / 1000
    table = utpf_calibration(nets, {"200000001": [tmp_path / "f.zip"]}, YEAR_2023, BAND)
    row = _row(table, "200000001")
    assert row["rate"] == pytest.approx(1_000_000 / gtfs_km)
    assert row["scheduled_commercial_km"] == pytest.approx(gtfs_km)
    assert row["trips"] == 1_000_000
    assert row["rate_source"] == "UTPF 2023"
    _assert_depth(table)


def test_multimodal_without_split_is_null(utpf: pd.DataFrame) -> None:
    table = utpf_calibration(utpf, {"200000002": 2_550_000.0}, YEAR_2023, BAND)
    row = _row(table, "200000002")
    assert pd.isna(row["rate"])
    assert row["rate_reason"] == null_reasons.UTPF_MULTIMODAL
    # No boardings figure is kept for a network whose bus share is unknown.
    assert pd.isna(row["trips"])
    _assert_depth(table)


def test_shared_aom_with_one_tcsp_network_is_null(utpf: pd.DataFrame) -> None:
    nets = utpf.copy()
    nets.loc[nets["network"].eq("Tramcity"), "aom_siren"] = "200000001"
    table = utpf_calibration(nets, {"200000001": 3_000_000.0}, YEAR_2023, BAND)
    row = _row(table, "200000001")
    assert pd.isna(row["rate"])
    assert row["rate_reason"] == null_reasons.UTPF_MULTIMODAL
    assert row["networks"] == "Busville | Tramcity"


def test_deadhead_band_only_gates_scope(utpf: pd.DataFrame) -> None:
    km_produced = 500_000.0
    scheduled = km_produced * 0.85  # implied deadhead 15%, inside 8.4-22.77%
    wide = utpf_calibration(utpf, {"200000001": scheduled}, YEAR_2023, BAND)
    narrow = utpf_calibration(utpf, {"200000001": scheduled}, YEAR_2023, (0.14, 0.16))
    for table in (wide, narrow):
        row = _row(table, "200000001")
        # The rate divides by scheduled km only: no deadhead share enters it.
        assert row["rate"] == pytest.approx(1_000_000 / scheduled)
        assert row["implied_deadhead_share"] == pytest.approx(0.15)
    for share in (0.05, 0.30):
        out = utpf_calibration(utpf, {"200000001": km_produced * (1 - share)}, YEAR_2023, BAND)
        row = _row(out, "200000001")
        assert pd.isna(row["rate"])
        assert row["rate_reason"] == null_reasons.UTPF_DEADHEAD_SCOPE
        assert row["implied_deadhead_share"] == pytest.approx(share)


def test_tcu_2016_is_sensitivity_only(utpf: pd.DataFrame) -> None:
    tcu = {"200000001": (900_000.0, 600_000.0), "200000002": (8_000_000.0, 2_000_000.0)}
    table = utpf_calibration(
        utpf, {"200000001": 425_000.0, "200000002": 2_550_000.0}, YEAR_2023, BAND, tcu_2016=tcu
    )
    bus, tram = _row(table, "200000001"), _row(table, "200000002")
    assert bus["rate"] == pytest.approx(1_000_000 / 425_000)
    assert bus["tcu_2016_rate"] == pytest.approx(900_000 / 600_000)
    # TCU 2016 never fills a central rate that UTPF 2023 leaves null.
    assert pd.isna(tram["rate"])
    assert tram["tcu_2016_rate"] == pytest.approx(4.0)
    assert (table["rate_source"].dropna() == "UTPF 2023").all()
    without = utpf_calibration(utpf, {"200000001": 425_000.0}, YEAR_2023, BAND)
    assert _row(without, "200000001")["rate"] == bus["rate"]
    assert _row(without, "200000001")["tcu_2016_rate_reason"] == null_reasons.UTPF_TCU_MISSING
    _assert_depth(table)


def test_network_without_siren_stays_null(utpf: pd.DataFrame) -> None:
    table = utpf_calibration(utpf, {}, YEAR_2023, BAND)
    row = table.set_index("networks").loc["Nowhere"]
    assert pd.isna(row["aom_siren"])
    assert pd.isna(row["rate"])
    assert row["rate_reason"] == null_reasons.UTPF_NO_SIREN
    _assert_depth(table)


def test_missing_values_and_gtfs_stay_null(utpf: pd.DataFrame) -> None:
    table = utpf_calibration(utpf, {}, YEAR_2023, BAND)
    assert _row(table, "200000004")["rate_reason"] == null_reasons.UTPF_VALUE_MISSING
    assert _row(table, "200000001")["rate_reason"] == null_reasons.UTPF_GTFS_UNMAPPED
    assert len(table) == 4
    _assert_depth(table)


STOP_TIMES_HEADER = ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"]


def test_stop_missing_from_stops_txt_is_null_not_shorter(tmp_path: Path) -> None:
    feed = _feed(tmp_path / "f.zip", stop_times=[
        STOP_TIMES_HEADER,
        ["T1", "08:00:00", "08:00:00", "S1", "1"], ["T1", "08:15:00", "08:15:00", "GHOST", "2"],
    ])
    assert annual_scheduled_bus_km([feed], YEAR_2023) == (None, null_reasons.UTPF_GTFS_UNTRACED)


def test_trip_without_stop_times_is_null_not_zero(tmp_path: Path) -> None:
    feed = _feed(tmp_path / "f.zip", trips=[
        ["route_id", "service_id", "trip_id"], ["R1", "MON", "T1"], ["R1", "MON", "T2"],
    ])
    assert annual_scheduled_bus_km([feed], YEAR_2023) == (None, null_reasons.UTPF_GTFS_UNTRACED)


def test_window_coverage_counts_bus_services_only(tmp_path: Path) -> None:
    # Bus service ends in June; a tram service runs all year in the same feed.
    feed = _feed(
        tmp_path / "f.zip",
        routes=[["route_id", "agency_id", "route_type"], ["R1", "A", "3"], ["TR", "A", "0"]],
        trips=[["route_id", "service_id", "trip_id"], ["R1", "MON", "T1"], ["TR", "ALL", "T9"]],
        calendar=[
            CALENDAR_HEADER,
            ["MON", "1", "0", "0", "0", "0", "0", "0", "20230101", "20230630"],
            ["ALL", "1", "1", "1", "1", "1", "1", "1", "20230101", "20231231"],
        ],
    )
    assert annual_scheduled_bus_km([feed], YEAR_2023) == (None, null_reasons.UTPF_GTFS_WINDOW)


def test_removed_calendar_date_does_not_extend_coverage(tmp_path: Path) -> None:
    feed = _feed(
        tmp_path / "f.zip",
        calendar=[CALENDAR_HEADER,
                  ["MON", "1", "0", "0", "0", "0", "0", "0", "20230101", "20230630"]],
        calendar_dates=[["service_id", "date", "exception_type"], ["MON", "20231231", "2"]],
    )
    assert annual_scheduled_bus_km([feed], YEAR_2023) == (None, null_reasons.UTPF_GTFS_WINDOW)


def test_calendar_dates_and_frequencies_count_runs(tmp_path: Path) -> None:
    # 52 Mondays, one removed, one Tuesday added; 08:00-09:00 every 20 min is 3 runs a day.
    feed = _feed(
        tmp_path / "f.zip",
        calendar_dates=[["service_id", "date", "exception_type"],
                        ["MON", "20230102", "2"], ["MON", "20230103", "1"]],
        frequencies=[["trip_id", "start_time", "end_time", "headway_secs"],
                     ["T1", "08:00:00", "09:00:00", "1200"]],
    )
    km, reason = annual_scheduled_bus_km([feed], YEAR_2023)
    assert reason is None
    assert km == pytest.approx(52 * 3 * _leg_km(), rel=1e-3)


def test_zero_headway_is_null_not_crash(tmp_path: Path) -> None:
    feed = _feed(tmp_path / "f.zip", frequencies=[
        ["trip_id", "start_time", "end_time", "headway_secs"], ["T1", "08:00:00", "09:00:00", "0"],
    ])
    assert annual_scheduled_bus_km([feed], YEAR_2023) == (None, null_reasons.UTPF_GTFS_UNTRACED)


def test_zero_km_produced_is_null_not_crash(utpf: pd.DataFrame) -> None:
    nets = utpf.copy()
    nets.loc[nets["network"].eq("Busville"), "km_produced_k"] = 0.0
    table = utpf_calibration(nets, {"200000001": 425_000.0}, YEAR_2023, BAND)
    row = _row(table, "200000001")
    assert pd.isna(row["rate"])
    assert row["rate_reason"] == null_reasons.UTPF_VALUE_MISSING
    _assert_depth(table)


def test_deadhead_register_scope_claims_only_what_it_states(tmp_path: Path) -> None:
    # The verifier never computes a scheduled-to-outturn ratio or its band, so it
    # must not expect a sentence that claims the ratio lies outside one.
    register = tmp_path / "aom_outturn.csv"
    register.write_text(
        "aom,year,trips,vehicle_km,source_file,scope\n"
        "200003325,2016,1,1,a.pdf,historical_bus_km_including_deadhead\n",
        encoding="utf-8",
    )
    claims = null_reasons.aom_scope_sentences(register)
    assert claims[0].endswith("Reported bus-km include deadheading.")
    assert not any("band" in claim for claim in claims)
