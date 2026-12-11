"""Cross-feed dedup folds only genuine duplicates, not distinct routes sharing a terminus and a first minute."""

from __future__ import annotations

import pandas as pd

from aequitas.france import process as pr


def _trip(feed: str, tid: str, *, last_dep: float | None = 540.0, n_stops: float | None = 12.0) -> dict:
    return {
        "feed": feed, "trip_id": tid, "route_type": 3, "first_lat": 48.8, "first_lon": 2.3,
        "last_lat": 48.9, "last_lon": 2.4, "first_dep_min": 480.0, "last_dep_min": last_dep,
        "n_stops": n_stops, "weight": 1, "weekday": True, "saturday": False, "sunday": False,
    }


def _removed(rows: list[dict]) -> int:
    _, report = pr.deduplicate_trips(pd.DataFrame(rows))
    return report["weekday"]["duplicate_trips_removed"]


def test_genuine_copy_in_a_second_feed_still_folds() -> None:
    assert _removed([_trip("a", "1"), _trip("b", "9")]) == 1


def test_express_and_local_with_same_terminus_and_first_minute_stay_apart() -> None:
    express = _trip("a", "1", last_dep=520.0, n_stops=5.0)  # arrives 20 min earlier, fewer stops
    local = _trip("b", "2", last_dep=560.0, n_stops=15.0)
    assert _removed([express, local]) == 0  # the old (mode, ends, first minute) key folded these


def test_same_end_time_different_stop_count_stays_apart() -> None:
    assert _removed([_trip("a", "1", n_stops=8.0), _trip("b", "2", n_stops=14.0)]) == 0


def test_unknown_last_time_never_matches_a_described_trip() -> None:
    assert _removed([_trip("a", "1", last_dep=None, n_stops=None), _trip("b", "2")]) == 0
    assert _removed([_trip("a", "1", last_dep=None, n_stops=None), _trip("b", "2", last_dep=None, n_stops=None)]) == 1


def test_frames_without_the_new_columns_keep_the_coarse_key() -> None:
    rows = [_trip("a", "1"), _trip("b", "2", last_dep=999.0)]
    legacy = pd.DataFrame(rows).drop(columns=["last_dep_min", "n_stops"])
    _, report = pr.deduplicate_trips(legacy)
    assert report["weekday"]["duplicate_trips_removed"] == 1


def test_float_noise_does_not_split_a_copy_across_cells() -> None:
    # 5.7785 and 5.7785000434 are the same point; rounded straight to 3 decimals they split.
    a = dict(_trip("a", "1"), first_lon=5.7785)
    b = dict(_trip("b", "9"), first_lon=5.7785000434)
    assert _removed([a, b]) == 1


def test_negative_zero_longitude_folds_with_zero() -> None:
    a = dict(_trip("a", "1"), first_lon=-0.0001)  # rounds to -0.0
    b = dict(_trip("b", "9"), first_lon=0.0)
    assert _removed([a, b]) == 1
