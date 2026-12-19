"""Synthetic inputs for the France reach cache tests."""

import hashlib
import json
import sys
from pathlib import Path
from types import ModuleType
from zipfile import ZipFile, ZipInfo

import geopandas as gpd
import pandas as pd
import pytest
from shapely import box

from aequitas.france import demographics, pipeline, reach
from aequitas.france.constants import (
    COG_GEOGRAPHY_YEAR,
    IGN_IRIS_ARCHIVE_SHA256,
    IGN_IRIS_ARCHIVE_URL,
    IGN_IRIS_EDITION,
    IRIS_POLYGONS_FILE,
    IRIS_POLYGONS_RECEIPT,
)


def mock_pack_demographics(
    monkeypatch: pytest.MonkeyPatch, areas: pd.DataFrame, density: pd.DataFrame,
) -> None:
    polygons = gpd.GeoDataFrame(
        areas[["iris_code", "com", "region"]],
        geometry=box(areas["lon"] - 0.02, areas["lat"] - 0.02,
                     areas["lon"] + 0.02, areas["lat"] + 0.02),
        crs=4326,
    )
    monkeypatch.setattr(
        pipeline, "_load_iris_geography", lambda _: (polygons, {"sha256": "fixture"}),
    )
    monkeypatch.setattr(pipeline, "_load_demographics", lambda *_: (areas, {"density": density}))


def pin_iris_polygons(folder: Path, *, edition: str = IGN_IRIS_EDITION) -> None:
    """Bind the fixture polygon parquet to the pinned IGN edition (see download_iris_polygons)."""
    digest = hashlib.sha256((folder / IRIS_POLYGONS_FILE).read_bytes()).hexdigest()
    (folder / IRIS_POLYGONS_RECEIPT).write_text(json.dumps({
        "edition": edition, "url": IGN_IRIS_ARCHIVE_URL,
        "archive_sha256": IGN_IRIS_ARCHIVE_SHA256, "parquet_sha256": digest,
    }), encoding="utf-8")


def write_pinned_grid(folder: Path, codes: list[str] | pd.Series) -> None:
    """Write pinned 100 m square IRIS polygons and a COG placing their communes in Occitanie."""
    codes = list(codes)
    gpd.GeoDataFrame(
        {"code_iris": codes, "code_insee": [code[:5] for code in codes]},
        geometry=[box(700_000 + 200 * i, 6_200_000, 700_100 + 200 * i, 6_200_100)
                  for i in range(len(codes))],
        crs=2154,
    ).to_parquet(folder / IRIS_POLYGONS_FILE)
    pin_iris_polygons(folder)
    communes = sorted({code[:5] for code in codes})
    pd.DataFrame({
        "TYPECOM": "COM", "COM": communes, "REG": "76",
        "DEP": [code[:2] for code in communes], "COMPARENT": "",
    }).to_csv(folder / f"fr1_cog_{COG_GEOGRAPHY_YEAR}.csv", index=False)


def write_census(folder: Path, areas: pd.DataFrame) -> None:
    totals = areas[["iris_code", "population"]].rename(
        columns={"iris_code": "GEO", "population": "OBS_VALUE"},
    ).assign(GEO_OBJECT="IRIS", TIME_PERIOD=2023, **demographics.POPULATION_FILTERS)
    rows = pd.concat([totals, totals.assign(AGE="Y_GE65"), totals.assign(IMMI="1")])
    with ZipFile(folder / "fr1_population_2023_melodi.zip", "w") as archive:
        archive.writestr("population_data.csv", rows.to_csv(index=False, sep=";"))


def write_iris_inputs(
    processed: Path, areas: pd.DataFrame, monkeypatch: pytest.MonkeyPatch,
) -> None:
    areas.to_parquet(processed / "iris_table.parquet")
    monkeypatch.setattr(
        reach, "read_rp2023_census", lambda *_: areas[["iris_code", "population"]],
    )


def make_feed(path: Path, trips: int) -> None:
    trip_rows = [f"r,w,t{i}\n" for i in range(trips)]
    stop_times = [
        f"t{i},{stop},08:{minute}:00,08:{minute}:00,{sequence}\n"
        for i in range(trips)
        for stop, minute, sequence in [("a", "00", 1), ("b", "10", 2)]
    ]
    tables = {
        "agency": "agency_name,agency_url,agency_timezone\nTest,https://example.test,Europe/Paris\n",
        "routes": "route_id,route_type,route_short_name\nr,3,12\n",
        "trips": "route_id,service_id,trip_id\n" + "".join(trip_rows),
        "stops": "stop_id,stop_name,stop_lat,stop_lon\na,A,42.2,9.1\nb,B,42.2,9.15\n",
        "calendar_dates": "service_id,date,exception_type\nw,20260819,1\n",
        "stop_times": "trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
        + "".join(stop_times),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, "w") as feed:
        for name, rows in tables.items():
            feed.writestr(ZipInfo(f"{name}.txt"), rows)


class FakeRouter:
    total_origins = 6

    def __init__(self, jar: Path) -> None:
        self.jar = jar
        self.calls: list[str] = []
        self.calls_after_resume = 0
        self.interrupt_at: int | None = None

    def routable(self, frame: pd.DataFrame) -> pd.Series:
        return pd.Series(True, index=frame.index)

    def matrix(self, starts: pd.DataFrame, ends: pd.DataFrame, day: str) -> pd.DataFrame:
        rows = []
        for code in starts.iris_code:
            if len(self.calls) == self.interrupt_at:
                raise KeyboardInterrupt
            self.calls.append(code)
            minutes = 13 + int(code.split("#")[0])
            rows.extend((code, dest_id, minutes) for dest_id in ends.dest_id)
        return pd.DataFrame(rows, columns=["from_id", "to_id", "travel_time"])


@pytest.fixture
def fake_router(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeRouter:
    jar = tmp_path / "r5.jar"
    jar.write_bytes(b"first jar")
    router = FakeRouter(jar)

    def cut(pbf: Path, jobs: dict, scratch: Path, **kwargs: object) -> None:
        for _, target in jobs.values():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(pbf.read_bytes())

    def make_router(extract: Path, gtfs: list[Path]) -> FakeRouter:
        assert extract.read_bytes() == b"synthetic OSM" and gtfs
        return router

    classpath = ModuleType("r5py.util.classpath")
    classpath.R5_CLASSPATH = str(jar)
    monkeypatch.setattr(reach, "use_java21", lambda: "fixture")
    monkeypatch.setitem(sys.modules, classpath.__name__, classpath)
    monkeypatch.setattr(reach, "extract_osm", cut)
    monkeypatch.setattr(reach, "screen_gtfs", lambda paths, **kwargs: (paths, {}))
    monkeypatch.setattr(reach, "R5Router", make_router)
    census = pd.DataFrame({
        "iris_code": [str(i) for i in range(router.total_origins)], "population": 100,
    })
    monkeypatch.setattr(reach, "read_rp2023_census", lambda *_: census)
    return router


def run_small_reach(
    root: Path, router: FakeRouter, chunk_size: int = 1, interrupt_after_origins: int | None = None
) -> pd.DataFrame:
    raw, processed = root / "raw", root / "processed"
    origins = pd.DataFrame(
        {
            "iris_code": [str(i) for i in range(router.total_origins)],
            "region": "corse",
            "lon": [9.1 + i / 100 for i in range(router.total_origins)],
            "lat": 42.2,
        }
    )
    if not processed.exists():
        make_feed(raw / "nap_gtfs/1.zip", trips=2)
        (raw / "nap_gtfs_catalog.json").write_text(
            '[{"resource_id":1,"url":"fixture"}]', encoding="utf-8"
        )
        (raw / "france-latest.osm.pbf").write_bytes(b"synthetic OSM")
        processed.mkdir()
        origins.to_parquet(processed / "iris_table.parquet")
        reach.prepare_supply(raw, processed)
        for i, kind in enumerate(reach.DEST_TYPES):
            pd.DataFrame(
                {"dest_id": [kind], "dest_type": [kind], "lon": [9.1 + i / 100], "lat": [42.2]}
            ).to_parquet(processed / f"destinations_{kind}.parquet")
    start = len(router.calls)
    router.interrupt_at = (
        start + interrupt_after_origins if interrupt_after_origins is not None else None
    )
    reach.run_reach(raw, processed, origins, "corse", chunk_size=chunk_size)
    router.calls_after_resume = len(router.calls) - start
    return pd.read_parquet(processed / "reach/corse/reach_france.parquet")
