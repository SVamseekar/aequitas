"""FR-04: verifier raw GTFS annual bus-km, kept for A7 and feed checks.

The per-AOM UTPF calibration rate no longer uses GTFS km (DECISIONS 2026-12-10);
its tests live in test_utpf_rates.py.
"""

from __future__ import annotations

import csv
import io
from datetime import date
from pathlib import Path
from zipfile import ZipFile

import pytest
from pyproj import Geod

from aequitas.verify.france import null_reasons
from aequitas.verify.france.a7 import annual_scheduled_bus_km

YEAR_2023 = (date(2023, 1, 1), date(2023, 12, 31))
STOP_A = (49.0, 2.0)
STOP_B = (49.0, 2.1)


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


STOP_TIMES_HEADER = ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"]


def test_stop_missing_from_stops_txt_is_null_not_shorter(tmp_path: Path) -> None:
    feed = _feed(tmp_path / "f.zip", stop_times=[
        STOP_TIMES_HEADER,
        ["T1", "08:00:00", "08:00:00", "S1", "1"], ["T1", "08:15:00", "08:15:00", "GHOST", "2"],
    ])
    assert annual_scheduled_bus_km([feed], YEAR_2023) == (None, null_reasons.UTPF_GTFS_UNTRACED)


def test_trip_without_stop_times_is_not_a_run(tmp_path: Path) -> None:
    # Ruling 2026-12-12: T2 has no stop_times row, so it adds no run, no km, no null.
    alone = _feed(tmp_path / "alone.zip")
    both = _feed(tmp_path / "both.zip", trips=[
        ["route_id", "service_id", "trip_id"], ["R1", "MON", "T1"], ["R1", "MON", "T2"],
    ])
    km, reason = annual_scheduled_bus_km([alone], YEAR_2023)
    assert reason is None and km is not None and km > 0
    assert annual_scheduled_bus_km([both], YEAR_2023) == (km, None)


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


def test_deadhead_band_check_uses_own_gtfs_km(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Own scheduled km / UTPF km produced: inside 77.23%-91.6% passes the scope check,
    # outside or untestable (null km) leaves the band claim admitted.
    import pandas as pd

    from aequitas.verify.france import a7, feed_links, policy

    utpf = pd.DataFrame({
        "network": ["In", "Out", "Null", "Tram"],
        "aom_siren": ["1", "2", "3", "4"],
        "bus_only": [True, True, True, False],
        "not_in_panel": [False] * 4,
        "trips_k": [1.0] * 4,
        "km_produced_k": [100.0] * 4,
        "page": ["1"] * 4,
    })
    km = {"1": 85_000.0, "2": 95_000.0, "3": None, "4": 1.0}
    monkeypatch.setattr(
        feed_links, "scheduled_feeds", lambda _root: ({s: [Path(s)] for s in km}, {}),
    )
    monkeypatch.setattr(
        a7, "annual_scheduled_bus_km",
        lambda feeds, _window: (km[str(feeds[0])], None if km[str(feeds[0])] else "x"),
    )
    outside, tested, out_of_band = policy._outside_band(tmp_path, utpf, (0.084, 0.2277))
    assert outside == {"2", "3"}
    assert (tested, out_of_band) == (2, 1)
