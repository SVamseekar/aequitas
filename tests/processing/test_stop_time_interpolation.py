"""Stop-time interpolation must not depend on chunk size or on stop_times row order."""

import random
from pathlib import Path
from zipfile import ZipFile

import pandas as pd
import pytest

from aequitas.core.gtfs_calendar import load_trip_flags, read_frequencies, stop_departure_chunks
from aequitas.processing.service_quality import _aggregate_to_lsoa, _stream_stop_times

# (trip_id, stop_sequence, stop_id, departure_time); "" = untimed stop
ROWS = [
    # Blank between two timed stops is placed; trailing blank is not.
    ("t1", 1, "P1", "08:00:00"), ("t1", 2, "P2", ""), ("t1", 3, "P3", "08:20:00"),
    ("t1", 4, "P4", ""),
    # Blank lands in the evening window (18:45).
    ("t2", 1, "Q1", "18:00:00"), ("t2", 2, "Q2", ""), ("t2", 3, "Q3", "19:30:00"),
    # Two consecutive blanks: 17:40 and 18:20.
    ("t3", 1, "R1", "17:00:00"), ("t3", 2, "R2", ""), ("t3", 3, "R3", ""),
    ("t3", 4, "R4", "19:00:00"), ("t3", 5, "R5", "19:30:00"),
    # Sunday-only trip: S2 is a desert unless its blank is interpolated.
    ("t4", 1, "S1", "09:00:00"), ("t4", 2, "S2", ""), ("t4", 3, "S3", "10:00:00"),
    # Frequency template: F2 is 08:15 on the template, so 3 departures after expansion.
    ("f", 1, "F1", "08:00:00"), ("f", 2, "F2", ""), ("f", 3, "F3", "08:30:00"),
]
ORDERS = {
    "sorted": list(range(len(ROWS))),
    "reversed": list(reversed(range(len(ROWS)))),
    # t3 split in two with the frequency template (expanded separately) in between.
    "split_around_frequency": [7, 8, 15, 16, 17, 9, 10, 11, 0, 1, 2, 3, 4, 5, 6, 12, 13, 14],
    # A|B|A: rows of one trip are never contiguous.
    "interleaved": [0, 4, 7, 12, 15, 1, 5, 8, 13, 16, 2, 6, 9, 14, 17, 3, 10, 11],
    **{f"shuffle_{seed}": random.Random(seed).sample(range(len(ROWS)), len(ROWS)) for seed in range(6)},
}
CHUNK_SIZES = [1, 2, 3, 7, 1_000_000]
LSOA = {"P2": "L1", "Q2": "L2", "R2": "L3", "R3": "L3", "S2": "L4", "F2": "L5", "P4": "L6"}


def make_feed(path: Path, order: list[int]) -> Path:
    body = "".join(
        "{},{},{},{}\n".format(*ROWS[i]) for i in order
    )
    files = {
        "calendar_dates": (
            "service_id,date,exception_type\nwk,20260106,1\nsu,20260111,1\n"
        ),
        "trips": (
            "route_id,service_id,trip_id\nr,wk,t1\nr,wk,t2\nr,wk,t3\nr,su,t4\nr,wk,f\n"
        ),
        "frequencies": (
            "trip_id,start_time,end_time,headway_secs,exact_times\nf,08:00:00,09:00:00,1200,1\n"
        ),
        "stop_times": "trip_id,stop_sequence,stop_id,departure_time\n" + body,
    }
    with ZipFile(path, "w") as zf:
        for name, content in files.items():
            zf.writestr(f"{name}.txt", content)
    return path


def run(tmp_path: Path, order: list[int], chunk_size: int) -> pd.DataFrame:
    feed = make_feed(tmp_path / "feed.zip", order)
    return (
        _stream_stop_times(feed, chunk_size=chunk_size)
        .sort_values(["stop_id", "day_type"]).reset_index(drop=True)
    )


def lsoa_flags(headways: pd.DataFrame) -> pd.DataFrame:
    stops = pd.DataFrame({"stop_id": list(LSOA), "lsoa_code": list(LSOA.values())})
    lsoas = pd.DataFrame({"LSOA21CD": sorted(set(LSOA.values()))})
    out = _aggregate_to_lsoa(headways, stops, lsoas)
    keep = ["lsoa_code", "total_weekday_departures", "total_sunday_departures",
            "evening_isolated", "sunday_desert", "last_service_min"]
    return out[keep].sort_values("lsoa_code").reset_index(drop=True)


def test_reference_values_when_rows_are_in_order(tmp_path: Path) -> None:
    result = run(tmp_path, ORDERS["sorted"], 1_000_000).set_index(["stop_id", "day_type"])
    assert result.loc[("P2", "weekday"), ["n_trips", "first_dep"]].tolist() == [1, 490]
    assert ("P4", "weekday") not in result.index  # trailing blank is not placed
    assert result.loc[("Q2", "weekday"), ["n_trips", "n_evening", "first_dep"]].tolist() == [1, 1, 1125]
    assert result.loc[("R2", "weekday"), "first_dep"] == 1060
    assert result.loc[("R3", "weekday"), "first_dep"] == 1100
    assert result.loc[("S2", "sunday"), ["n_trips", "first_dep"]].tolist() == [1, 570]
    assert result.loc[("F2", "weekday"), ["n_trips", "first_dep", "last_dep"]].tolist() == [3, 495, 535]


@pytest.mark.parametrize("order_name", list(ORDERS))
@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
def test_results_independent_of_chunking_and_row_order(
    tmp_path: Path, order_name: str, chunk_size: int,
) -> None:
    expected = run(tmp_path, ORDERS["sorted"], 1_000_000)
    got = run(tmp_path, ORDERS[order_name], chunk_size)
    pd.testing.assert_frame_equal(got, expected)  # n_trips, headways, evening counts
    pd.testing.assert_frame_equal(lsoa_flags(got), lsoa_flags(expected))  # desert / isolation flags
    assert lsoa_flags(got).set_index("lsoa_code").loc["L4", "sunday_desert"] == False  # noqa: E712


# ---- one placement rule across scheduled trips, frequency templates and reach chunks ----


def write_feed(path: Path, stop_times: str, frequencies: str = "") -> Path:
    files = {
        "calendar_dates": "service_id,date,exception_type\nwk,20260106,1\n",
        "trips": "route_id,service_id,trip_id\nr,wk,s\nr,wk,f\n",
        "stop_times": "trip_id,stop_sequence,stop_id,departure_time\n" + stop_times,
        "frequencies": (
            "trip_id,start_time,end_time,headway_secs,exact_times\n" + frequencies
        ),
    }
    with ZipFile(path, "w") as zf:
        for name, content in files.items():
            zf.writestr(f"{name}.txt", content)
    return path


def weekday_departures(headways: pd.DataFrame) -> dict[str, tuple[int, int, int]]:
    """stop_id -> (n_trips, first_dep, last_dep) on the weekday reference date."""
    weekday = headways.loc[headways["day_type"] == "weekday"].set_index("stop_id")
    return {
        stop: (int(row.n_trips), int(row.first_dep), int(row.last_dep))
        for stop, row in weekday.iterrows()
    }


def test_invalid_stop_times_are_untimed_and_extended_hours_are_valid(tmp_path: Path) -> None:
    feed = write_feed(
        tmp_path / "invalid_times.zip",
        "s,1,A,25:10:05\n"
        "s,2,B,18:29:60\n"
        "s,3,C,25:13:55\n"
        "s,4,D,18:29:60\n"
        "s,5,E,25:60:05\n"
        "s,6,F,25:20:05extra\n",
    )
    got = weekday_departures(_stream_stop_times(feed, chunk_size=2))
    # Interpolation lands exactly at 25:12:00 using the seconds from both anchors.
    assert got == {"A": (1, 1510, 1510), "B": (1, 1512, 1512), "C": (1, 1513, 1513)}


def test_scheduled_trip_and_frequency_template_place_identically(tmp_path: Path) -> None:
    # Blanks fall at 08:00:46.67 and 08:01:23.33: round-half-even on minutes and
    # floor on seconds used to disagree here. One rule now: floor, for both.
    template = [
        ("1", "08:00:10"), ("2", ""), ("3", ""), ("4", "08:02:00"), ("5", "08:03:30"),
    ]
    scheduled = "".join(f"s,{seq},A{seq},{time}\n" for seq, time in template)
    frequency = "".join(f"f,{seq},B{seq},{time}\n" for seq, time in template)
    feed = write_feed(
        tmp_path / "same.zip", scheduled + frequency,
        "f,08:00:10,08:00:11,1,1\n",  # one departure, at the anchor == the scheduled trip
    )
    got = weekday_departures(_stream_stop_times(feed, chunk_size=2))
    assert [got[f"A{seq}"][1] for seq, _ in template] == [480, 480, 481, 482, 483]
    assert [got[f"B{seq}"] for seq, _ in template] == [got[f"A{seq}"] for seq, _ in template]


@pytest.mark.parametrize(("reverse", "chunk_size"), [(False, 10), (True, 1)])
def test_frequency_shift_of_59_point_2_seconds_at_evening_boundary(
    tmp_path: Path, reverse: bool, chunk_size: int,
) -> None:
    # 296 seconds across five intervals puts F2 exactly 59.2 seconds after the anchor.
    times = ["08:00:00", "", "", "", "", "08:04:56"]
    rows = [f"f,{i},F{i},{time}\n" for i, time in enumerate(times, start=1)]
    if reverse:
        rows.reverse()
    feed = write_feed(tmp_path / "boundary.zip", "".join(rows), "f,18:29:00,18:29:02,1,1\n")
    result = _stream_stop_times(feed, chunk_size=chunk_size).set_index(["stop_id", "day_type"])
    stop = result.loc[("F2", "weekday")]
    assert (stop.first_dep, stop.last_dep, stop.n_evening) == (18 * 60 + 29, 18 * 60 + 30, 1)


def test_frequency_template_with_blank_first_stop_keeps_the_trip(tmp_path: Path) -> None:
    template = [(1, ""), (2, "08:10:00"), (3, ""), (4, "08:30:00"), (5, "")]
    rows = "".join(f"f,{seq},F{seq},{time}\n" for seq, time in template)
    rows += "".join(f"s,{seq},S{seq},{time}\n" for seq, time in template)
    feed = write_feed(tmp_path / "blank_first.zip", rows, "f,09:00:00,10:00:00,1800,1\n")
    got = weekday_departures(_stream_stop_times(feed, chunk_size=3))
    # Anchor is the first timed stop (08:10); the unbracketed blanks are dropped.
    assert "F1" not in got and "F5" not in got
    assert got["F2"] == (2, 540, 570)
    assert got["F3"] == (2, 550, 580)  # interpolated stop shifts with the anchor
    assert got["F4"] == (2, 560, 590)
    # A scheduled trip drops the same blanks.
    assert "S1" not in got and "S5" not in got
    assert got["S3"] == (1, 500, 500)


def chunk_visits(feed: Path, chunk_size: int) -> pd.DataFrame:
    with ZipFile(feed) as zf:
        trips = pd.read_csv(zf.open("trips.txt"), dtype=str)
        frequencies = read_frequencies(zf)
        flags = load_trip_flags(zf, trips, country="england", frequencies=frequencies)
        chunks = list(stop_departure_chunks(
            zf, "stop_times.txt", flags[["weekday", "sunday"]], frequencies,
            chunk_size=chunk_size,
        ))
    visits = pd.concat(chunks, ignore_index=True)
    assert not visits["dep_min"].isna().any()  # unplaced blanks are absent, never NaN
    visits = visits.loc[visits["weekday"] | visits["sunday"]]
    return visits.sort_values(["trip_id", "stop_id", "dep_min"]).reset_index(drop=True)


@pytest.mark.parametrize("order_name", list(ORDERS))
@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
def test_stop_departure_chunks_independent_of_chunking_and_order(
    tmp_path: Path, order_name: str, chunk_size: int,
) -> None:
    expected = chunk_visits(make_feed(tmp_path / "ref.zip", ORDERS["sorted"]), 1_000_000)
    got = chunk_visits(make_feed(tmp_path / "got.zip", ORDERS[order_name]), chunk_size)
    pd.testing.assert_frame_equal(got, expected)
    assert "P2" in set(got["stop_id"])  # blank interpolated across chunk boundaries
    assert "P4" not in set(got["stop_id"])  # trailing blank dropped


@pytest.mark.parametrize("order_name", ["sorted", "reversed", "interleaved", "shuffle_3"])
def test_stop_departure_chunks_equal_stream_stop_times_visits(
    tmp_path: Path, order_name: str,
) -> None:
    feed = make_feed(tmp_path / "feed.zip", ORDERS[order_name])
    visits = chunk_visits(feed, 7)
    headways = _stream_stop_times(feed, chunk_size=7)
    for day_type in ("weekday", "sunday"):
        from_chunks = {
            stop: (len(minutes), int(minutes.min()), int(minutes.max()))
            for stop, minutes in visits.loc[visits[day_type]].groupby("stop_id")["dep_min"]
        }
        from_stream = headways.loc[headways["day_type"] == day_type].set_index("stop_id")
        assert from_chunks == {
            stop: (int(row.n_trips), int(row.first_dep), int(row.last_dep))
            for stop, row in from_stream.iterrows()
        }
