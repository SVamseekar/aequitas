"""France service counts: unknown stays NULL end to end (null != 0), dedup keeps distinct routes."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pandas as pd

from aequitas.france import process as pr

NATIONAL = {"weekday": "2026-12-02", "saturday": "2026-12-05", "sunday": "2026-12-06"}


def _feed(
    path: Path, stops: dict[str, tuple[float, float]], *, calendar: bool, trip: str = "t1", weekend: int = 0,
) -> Path:
    """One weekday route over the given stops; with ``calendar=False`` no calendar tables exist."""
    ids = list(stops)
    files = {
        "stops.txt": "stop_id,stop_lat,stop_lon\n" + "".join(f"{s},{la},{lo}\n" for s, (la, lo) in stops.items()),
        "routes.txt": "route_id,route_type\nR,3\n",
        "trips.txt": f"trip_id,route_id,service_id\n{trip},R,SV\n",
        "stop_times.txt": "trip_id,stop_sequence,stop_id,departure_time\n"
        + "".join(f"{trip},{q},{s},{h}\n" for q, (s, h) in enumerate(zip(ids, ("08:00:00", "20:10:00")), 1)),
    }
    if calendar:
        files["calendar.txt"] = (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            f"SV,1,1,1,1,1,{weekend},{weekend},20261101,20261231\n"
        )
        files["calendar_dates.txt"] = "service_id,date,exception_type\n"
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return path


def test_calendarless_feed_stays_null_not_zero_after_merge(tmp_path: Path) -> None:
    gtfs = tmp_path / "gtfs"
    gtfs.mkdir()
    _feed(gtfs / "100.zip", {"S1": (48.80, 2.30), "S2": (48.81, 2.31)}, calendar=True)  # weekdays only
    _feed(gtfs / "300.zip", {"S6": (45.00, 4.00), "S7": (45.01, 4.01)}, calendar=True, trip="w1", weekend=1)
    _feed(gtfs / "200.zip", {"S4": (47.00, 1.00), "S5": (47.01, 1.01)}, calendar=False, trip="u1")

    _, undated_svc, meta = pr.harvest_one_gtfs(gtfs / "200.zip", "200", mode="bus", national_dates=NATIONAL)
    assert meta["undated"] is True
    assert undated_svc[["weekday", "evening", "sunday"]].isna().all().all()

    stops, svc, _ = pr.merge_nap_feeds(gtfs, mode="bus", dedup=False)
    by = svc.set_index("stop_id")
    # Sunday has a reference date (feed 300), so feed 100 not running Sundays is a real 0
    assert by.loc["100:S1", "weekday"] == 1 and by.loc["100:S1", "sunday"] == 0
    assert by.loc["300:S6", "sunday"] == 1
    assert by.loc["200:S4", ["weekday", "evening", "sunday"]].isna().all()  # undated feed: NULL, not 0

    areas = pd.DataFrame({
        "iris_code": ["a", "b"], "com": ["1", "2"], "lat": [48.80, 47.00], "lon": [2.30, 1.00],
        "population": [10.0, 10.0],
    })
    out = pr.attach_service_flags(areas, svc, stops).set_index("iris_code")
    assert out.loc["a", "weekday_trips"] == 1 and bool(out.loc["a", "sunday_desert"])  # observed 0 Sunday
    for col in ("weekday_trips", "evening_trips", "sunday_trips", "no_service", "evening_isolated", "sunday_desert"):
        assert pd.isna(out.loc["b", col]), col  # only an undated feed serves it: unknown, never 0 / desert
    assert pd.isna(out.loc["b", "sqi"])
