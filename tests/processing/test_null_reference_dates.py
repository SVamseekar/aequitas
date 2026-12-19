"""An unavailable GTFS reference date must flow as NULL, never as zero."""

from fractions import Fraction
from math import floor
from pathlib import Path

import pandas as pd
import pytest

from aequitas.core import gtfs_calendar
from aequitas.core.gtfs_calendar import (
    load_trip_flags,
    stop_departure_chunks,
    unavailable_day_types,
)
from aequitas.ireland.process import build_ireland_areas, load_tfi_stop_times_sample
from aequitas.netherlands.process import build_nl_areas, load_ovapi_stop_times
from aequitas.processing.service_quality import (
    _aggregate_to_lsoa,
    _compute_sqi,
    _stream_stop_times,
)

from .test_gtfs_calendar import read_trips, write_feed

STOPS = pd.DataFrame({
    "stop_id": ["A", "B"], "stop_lat": [53.35, 53.351], "stop_lon": [-6.26, -6.26],
})


def _feed(path: Path, *, sunday: bool) -> Path:
    # 2026-01-06 is a Tuesday, 2026-01-11 a Sunday.
    dates = "service_id,date,exception_type\nwk,20260106,1\n"
    trips = "route_id,service_id,trip_id\nr,wk,t1\nr,wk,t2\n"
    times = "trip_id,stop_id,departure_time\nt1,A,08:00:00\nt2,B,19:00:00\n"
    if sunday:
        dates += "su,20260111,1\n"
        trips += "r,su,t3\n"
        times += "t3,A,10:00:00\n"
    return write_feed(path, {
        "calendar_dates": dates, "trips": trips, "stop_times": times,
        "routes": "route_id,route_type\nr,3\n",
        "stops": "stop_id,stop_lat,stop_lon\nA,53.35,-6.26\nB,53.351,-6.26\n",
    })


@pytest.fixture
def weekday_only(tmp_path: Path) -> Path:
    return _feed(tmp_path / "weekday_only.zip", sunday=False)


@pytest.fixture
def with_sunday(tmp_path: Path) -> Path:
    return _feed(tmp_path / "with_sunday.zip", sunday=True)


def test_calendar_distinguishes_no_reference_date_from_idle_day(
    weekday_only: Path, with_sunday: Path,
) -> None:
    from zipfile import ZipFile

    for feed, expected in ((weekday_only, {"saturday", "sunday"}), (with_sunday, {"saturday"})):
        with ZipFile(feed) as zf:
            flags = load_trip_flags(zf, read_trips(feed), country="ireland")
        assert unavailable_day_types(flags) == expected
    assert unavailable_day_types(pd.DataFrame()) == set()


def test_count_stop_service_opt_in_nulls_unavailable_day_types(
    weekday_only: Path, with_sunday: Path,
) -> None:
    from zipfile import ZipFile

    with ZipFile(weekday_only) as zf:
        flags = load_trip_flags(zf, read_trips(weekday_only), country="ireland")
        nulled = gtfs_calendar.count_stop_service(
            zf, "stop_times.txt", flags, evening_start=18 * 60 + 30, unavailable_as_null=True,
        )
        legacy = gtfs_calendar.count_stop_service(
            zf, "stop_times.txt", flags, evening_start=18 * 60 + 30,
        )
    assert nulled["sunday"].isna().all() and nulled["weekday"].notna().all()
    assert nulled.set_index("stop_id")["weekday"].to_dict() == {"A": 1, "B": 1}
    assert legacy["sunday"].tolist() == [0, 0]  # default stays additive for other countries

    # A Sunday that exists but has no service at stop B is a real zero.
    with ZipFile(with_sunday) as zf:
        flags = load_trip_flags(zf, read_trips(with_sunday), country="ireland")
        real = gtfs_calendar.count_stop_service(
            zf, "stop_times.txt", flags, evening_start=18 * 60 + 30, unavailable_as_null=True,
        )
    assert real.set_index("stop_id")["sunday"].to_dict() == {"A": 1, "B": 0}


def test_england_sunday_without_reference_date_is_null_not_desert(weekday_only: Path) -> None:
    headways = _stream_stop_times(weekday_only, chunk_size=10)
    stops = pd.DataFrame({"stop_id": ["A", "B"], "lsoa_code": ["L1", "L2"]})
    lsoas = pd.DataFrame({"LSOA21CD": ["L1", "L2", "L3"]})
    out = _aggregate_to_lsoa(headways, stops, lsoas).set_index("lsoa_code")

    assert out["total_sunday_departures"].isna().all()
    assert out["sunday_desert"].isna().all()
    assert out.attrs["gtfs_reference_date_reasons"]["weekday_only.zip"]["sunday"] == (
        "no_active_trips"
    )
    # With one weekday departure and no Sunday date, the remaining weights sum to 0.50.
    assert out.loc["L1", "sqi"] == pytest.approx(0.20 / 0.50)
    assert out.loc["L3", "no_service"]  # weekday gaps stay genuine zero-service


def test_england_real_sunday_zero_is_still_a_desert(with_sunday: Path) -> None:
    headways = _stream_stop_times(with_sunday, chunk_size=10)
    stops = pd.DataFrame({"stop_id": ["A", "B"], "lsoa_code": ["L1", "L2"]})
    lsoas = pd.DataFrame({"LSOA21CD": ["L1", "L2"]})
    out = _aggregate_to_lsoa(headways, stops, lsoas).set_index("lsoa_code")
    assert out["total_sunday_departures"].to_dict() == {"L1": 1, "L2": 0}
    assert out["sunday_desert"].astype(bool).to_dict() == {"L1": False, "L2": True}


def test_england_weekday_without_reference_date_has_null_sqi(tmp_path: Path) -> None:
    feed = write_feed(tmp_path / "sunday_only.zip", {
        "calendar_dates": "service_id,date,exception_type\nsu,20260111,1\n",
        "trips": "route_id,service_id,trip_id\nr,su,t3\n",
        "stop_times": "trip_id,stop_id,departure_time\nt3,A,10:00:00\n",
    })
    headways = _stream_stop_times(feed, chunk_size=10)
    out = _aggregate_to_lsoa(
        headways, pd.DataFrame({"stop_id": ["A"], "lsoa_code": ["L1"]}),
        pd.DataFrame({"LSOA21CD": ["L1"]}),
    )
    assert out["sqi"].isna().all()
    assert out["no_service"].isna().all()
    assert out["total_weekday_departures"].isna().all()


def test_sqi_available_sunday_keeps_original_weights() -> None:
    frame = pd.DataFrame({
        "mean_headway_min": [30.0], "last_service_min": [1200.0], "first_service_min": [360.0],
        "total_weekday_departures": [50], "total_sunday_departures": [10],
    })
    # 0.4*50 + 0.2*77.78 + 0.2*50 + 0.1*50 + 0.1*40
    assert _compute_sqi(frame).iloc[0] == pytest.approx(54.56)


def test_sqi_renormalises_missing_headway_only_for_served_area() -> None:
    frame = pd.DataFrame({
        "mean_headway_min": [None, None, 30.0],
        "first_service_min": [1200, None, 1170], "last_service_min": [1200, None, 1200],
        "total_weekday_departures": [1, 0, 2], "total_sunday_departures": [0, 0, 0],
    })
    # One 20:00 departure scores 1 for frequency and 50 for evening, with 0.60 total weight.
    assert _compute_sqi(frame).tolist() == pytest.approx([8.67, 0, 25.96])


@pytest.mark.parametrize("country", ["ireland", "netherlands"])
def test_ireland_netherlands_null_sunday_flows_to_areas(
    country: str, weekday_only: Path, with_sunday: Path,
) -> None:
    areas = pd.DataFrame({
        "sa_code": ["X", "Y"], "buurt_code": ["X", "Y"], "lat": [53.35, 53.5],
        "lon": [-6.26, -6.0], "population": [100, 100], "stedelijkheid": [1, 5],
    })
    load, build = (
        (load_tfi_stop_times_sample, build_ireland_areas) if country == "ireland"
        else (load_ovapi_stop_times, build_nl_areas)
    )

    no_sunday = build(areas=areas, stops=STOPS, stop_times=load(weekday_only))
    assert no_sunday["sunday_trips"].isna().all()
    assert no_sunday["sunday_desert"].isna().all()
    assert no_sunday["weekday_trips"].tolist() == [2, 0]  # genuine weekday zero kept
    assert no_sunday["no_service"].tolist() == [False, True]
    assert no_sunday["sqi"].notna().all()

    real = build(areas=areas, stops=STOPS, stop_times=load(with_sunday))
    assert real["sunday_trips"].tolist() == [1, 0]
    assert real["sunday_desert"].astype(bool).tolist() == [False, True]


@pytest.mark.parametrize("country", ["ireland", "netherlands"])
def test_ireland_netherlands_null_weekday_is_not_zero_or_imputed(
    country: str, tmp_path: Path,
) -> None:
    feed = write_feed(tmp_path / "sunday_only.zip", {
        "calendar_dates": "service_id,date,exception_type\nsu,20260111,1\n",
        "trips": "route_id,service_id,trip_id\nr,su,t3\n",
        "stop_times": "trip_id,stop_id,departure_time\nt3,A,10:00:00\n",
        "routes": "route_id,route_type\nr,3\n",
    })
    areas = pd.DataFrame({
        "sa_code": ["X"], "buurt_code": ["X"], "lat": [53.35], "lon": [-6.26],
        "population": [100], "stedelijkheid": [1],
    })
    load, build = (
        (load_tfi_stop_times_sample, build_ireland_areas) if country == "ireland"
        else (load_ovapi_stop_times, build_nl_areas)
    )
    out = build(areas=areas, stops=STOPS, stop_times=load(feed))
    for col in ("weekday_trips", "evening_trips", "no_service", "evening_isolated", "sqi",
                "trips_per_capita"):
        assert out[col].isna().all(), col
    assert out["sunday_trips"].tolist() == [1]


def _clock_seconds(text: str) -> int | None:
    parts = text.split(":")
    return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2]) if text else None


def _reference_expand(
    raw: pd.DataFrame, frequencies: dict[str, list], flags: pd.DataFrame,
) -> pd.DataFrame:
    """Independent per-trip oracle of the one placement rule (exact fractions).

    Order by stop_sequence (file order breaks ties); anchor on the first timed
    stop; blanks between two timed stops are interpolated by position; blanks
    outside are dropped; the final time floors to a whole minute.
    """
    rows = []
    raw = raw.assign(seq=pd.to_numeric(raw["stop_sequence"]), file_order=range(len(raw)))
    for trip_id, group in raw.groupby("trip_id", sort=False):
        group = group.sort_values(["seq", "file_order"])
        times = [_clock_seconds(t) for t in group["departure_time"]]
        timed = [i for i, t in enumerate(times) if t is not None]
        if not timed:
            continue
        anchor = times[timed[0]]
        for i, stop_id in enumerate(group["stop_id"]):
            if times[i] is not None:
                seconds = Fraction(times[i])
            else:
                before = [j for j in timed if j < i]
                after = [j for j in timed if j > i]
                if not before or not after:
                    continue
                lo, hi = before[-1], after[0]
                seconds = times[lo] + Fraction(times[hi] - times[lo], hi - lo) * (i - lo)
            if trip_id in frequencies:
                starts = [
                    window.start + n * window.headway
                    for window in frequencies[trip_id] for n in range(window.departures)
                ]
                minutes = [floor((seconds - anchor + start) / 60) for start in starts]
            else:
                minutes = [floor(seconds / 60)]
            rows += [(trip_id, stop_id, minute) for minute in minutes]
    out = pd.DataFrame(rows, columns=["trip_id", "stop_id", "dep_min"])
    return out.join(flags[["weekday"]], on="trip_id")


def test_stop_departure_chunks_match_independent_oracle(tmp_path: Path) -> None:
    from zipfile import ZipFile

    trips = [f"t{i}" for i in range(40)]
    feed = write_feed(tmp_path / "freq.zip", {
        "calendar_dates": "service_id,date,exception_type\ns,20260106,1\n",
        "trips": "route_id,service_id,trip_id\n" + "".join(f"r,s,{t}\n" for t in trips),
        "frequencies": "trip_id,start_time,end_time,headway_secs\n" + "".join(
            f"{t},0{6 + i % 3}:00:00,0{8 + i % 2}:30:00,{300 + 60 * (i % 4)}\n"
            + (f"{t},17:00:00,19:00:00,900\n" if i % 5 == 0 else "")
            for i, t in enumerate(trips) if i % 2 == 0
        ),
        "stop_times": "trip_id,stop_sequence,stop_id,departure_time\n" + "".join(
            f"{t},{seq},S{seq},"
            f"{'' if (i + seq) % 3 == 0 else f'0{seq}:{seq * 7:02d}:{i % 60:02d}'}\n"
            for i, t in enumerate(trips) for seq in (1, 2, 3, 4)
        ) + "ghost,1,S1,05:00:00\n",
    })
    with ZipFile(feed) as zf:
        flags = load_trip_flags(zf, read_trips(feed), country="ireland")
        frequencies = gtfs_calendar.read_frequencies(zf)
        got = pd.concat(
            list(stop_departure_chunks(
                zf, "stop_times.txt", flags[["weekday"]], frequencies, chunk_size=50,
            )),
            ignore_index=True,
        )
        with zf.open("stop_times.txt") as fh:
            raw = pd.read_csv(fh, dtype=str, keep_default_na=False)
    raw = raw.loc[raw["trip_id"].isin(trips)]
    want = _reference_expand(raw, frequencies, flags)

    cols = ["trip_id", "stop_id", "weekday", "dep_min"]
    assert set(got.columns) == set(cols)
    sort = lambda f: f[cols].sort_values(cols).reset_index(drop=True)  # noqa: E731
    pd.testing.assert_frame_equal(sort(got), sort(want), check_dtype=False)
    assert len(got) > 1000
