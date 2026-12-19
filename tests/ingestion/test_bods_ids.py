"""Synthetic tests for BODS identifier parsing."""

from pathlib import Path
from zipfile import ZipFile

import pandas as pd

from aequitas.ingestion.bods import load_bods_calendar, load_bods_stops, load_bods_trips


def test_bods_loaders_preserve_identifier_text(tmp_path: Path) -> None:
    feed = tmp_path / "bods.zip"
    with ZipFile(feed, "w") as archive:
        archive.writestr(
            "stops.txt",
            "stop_id,parent_station,zone_id,level_id,stop_lat,stop_lon\n"
            "001,NA,003,004,51.5,-0.1\nNA,,003,004,NA,-0.1\n",
        )
        archive.writestr(
            "trips.txt",
            "route_id,service_id,trip_id,block_id,shape_id,direction_id\n"
            "001,002,NA,003,004,0\n",
        )
        archive.writestr("calendar.txt", "service_id,monday\n002,1\nNA,0\n")

    stops = load_bods_stops(feed).set_index("stop_id")
    assert stops.loc["001", ["parent_station", "zone_id", "level_id"]].tolist() == [
        "NA", "003", "004",
    ]
    assert pd.isna(stops.loc["NA", "parent_station"])
    assert pd.isna(stops.loc["NA", "stop_lat"])
    assert stops.loc["001", "stop_lat"] == 51.5
    assert load_bods_trips(feed).iloc[0].tolist() == ["001", "002", "NA", "003", "004", 0]
    assert load_bods_calendar(feed).set_index("service_id")["monday"].to_dict() == {
        "002": 1, "NA": 0,
    }
