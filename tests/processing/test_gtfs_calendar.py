"""Tiny GTFS feeds with hand-checked service dates and departure counts."""

from collections.abc import Mapping
from datetime import date
from json import loads
from pathlib import Path
from zipfile import ZipFile

import geopandas as gpd
import pandas as pd
import pyarrow.parquet as pq
import pytest
from shapely.geometry import box

from aequitas.core.config import PipelineConfig
from aequitas.core.gtfs_calendar import (
    REFERENCE_DATES,
    load_trip_flags,
    public_holidays,
    read_cached_counts,
    write_cached_counts,
)
from aequitas.france.process import build_fr_areas, merge_nap_feeds
from aequitas.france.process import write_processed as write_fr_processed
from aequitas.ireland.process import build_ireland_areas, load_tfi_stop_times_sample
from aequitas.ireland.process import write_processed as write_ie_processed
from aequitas.netherlands.process import build_nl_areas, load_ovapi_stop_times
from aequitas.netherlands.process import write_processed as write_nl_processed
from aequitas.processing import service_quality
from aequitas.processing.route_trip_frequency import compute_route_trip_frequency
from aequitas.processing.service_quality import _stream_stop_times, compute_service_quality


def write_feed(path: Path, files: dict[str, str]) -> Path:
    with ZipFile(path, "w") as zf:
        for name, content in files.items():
            zf.writestr(f"{name}.txt", content)
    return path


@pytest.fixture
def weekly_feed(tmp_path: Path) -> Path:
    return write_feed(tmp_path / "weekly.zip", {
        "calendar": (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            "01,0,1,1,1,0,1,1,20260106,20260111\n"
            "removed,0,1,0,0,0,0,0,20260106,20260106\n"
            "early,1,1,1,1,1,0,0,20260105,20260105\n"
            "late,0,1,1,1,0,0,0,20260107,20260107\n"
            "sun,0,0,0,0,0,0,1,20260111,20260111\n"
        ),
        "calendar_dates": (
            "service_id,date,exception_type\n"
            "removed,20260106,2\n"
            "added,20260106,1\n"
        ),
        "trips": (
            "route_id,service_id,trip_id\n"
            "r,01,01\nr,01,02\nr,removed,3\nr,early,4\nr,late,5\nr,added,6\nr,sun,7\n"
        ),
        "stop_times": (
            "trip_id,stop_id,departure_time\n"
            "01,A,08:00:00\n01,B,19:00:00\n02,A,08:00:00\n"
            "3,B,19:00:00\n4,A,19:00:00\n5,B,19:00:00\n6,A,25:00:00\n7,C,19:00:00\n"
        ),
        "routes": "route_id,route_type\nr,3\n",
        "stops": "stop_id,stop_lat,stop_lon\nA,48.85,2.35\nB,48.86,2.35\nC,48.87,2.35\n",
    })


def with_dublin_stops(feed: Path) -> Path:
    """Copy a feed with its stops in Dublin: the Ireland loader drops stops outside the Republic."""
    target = feed.parent / "ireland"
    target.mkdir()
    with ZipFile(feed) as zf:
        files = {Path(name).stem: zf.read(name).decode() for name in zf.namelist()}
    stop_ids = [row.split(",")[0] for row in files["stops"].splitlines()[1:]]
    files["stops"] = "stop_id,stop_lat,stop_lon\n" + "".join(
        f"{stop_id},53.35,{-6.26 - i / 100:.2f}\n" for i, stop_id in enumerate(stop_ids)
    )
    return write_feed(target / feed.name, files)


def read_trips(path: Path) -> pd.DataFrame:
    with ZipFile(path) as zf, zf.open("trips.txt") as fh:
        return pd.read_csv(fh, dtype=str)


def stop_counts(result: pd.DataFrame) -> dict[str, dict[str, int]]:
    return result.set_index("stop_id")[["weekday", "evening", "sunday"]].to_dict("index")


EXPECTED = {
    "A": {"weekday": 3, "evening": 1, "sunday": 2},
    "B": {"weekday": 1, "evening": 1, "sunday": 1},
    "C": {"weekday": 0, "evening": 0, "sunday": 1},
}


def test_england_loader_counts_each_reference_day(weekly_feed: Path) -> None:
    result = _stream_stop_times(weekly_feed, read_trips(weekly_feed), chunk_size=2)
    assert result.set_index(["stop_id", "day_type"])["n_trips"].to_dict() == {
        ("A", "weekday"): 3, ("A", "saturday"): 2, ("A", "sunday"): 2,
        ("B", "weekday"): 1, ("B", "saturday"): 1, ("B", "sunday"): 1,
        ("C", "sunday"): 1,
    }
    assert result.set_index(["stop_id", "day_type"]).loc[("B", "weekday"), "n_evening"] == 1
    assert result.attrs["gtfs_reference_dates"]["weekly.zip"] == {
        "weekday": "2026-01-06", "saturday": "2026-01-10", "sunday": "2026-01-11",
    }


def test_ireland_loader_uses_calendar_dates(weekly_feed: Path) -> None:
    assert stop_counts(load_tfi_stop_times_sample(with_dublin_stops(weekly_feed))) == EXPECTED


def test_netherlands_loader_replaces_legacy_cache(weekly_feed: Path) -> None:
    cache = weekly_feed.parent / "stop_service_bus.parquet"
    pd.DataFrame({"stop_id": ["A"], "weekday": [99]}).to_parquet(cache)
    result = load_ovapi_stop_times(weekly_feed)
    assert stop_counts(result) == EXPECTED
    cached_dates = pd.read_parquet(cache).attrs["gtfs_reference_dates"]["weekly.zip"]
    assert cached_dates["weekday"] == "2026-01-06"


def test_count_cache_round_trip_without_pandas_attrs(weekly_feed: Path) -> None:
    cache = weekly_feed.with_suffix(".parquet")
    overrides = {"weekday": "2026-01-06"}
    counts = pd.DataFrame({"stop_id": ["A"], "weekday": [3]})
    counts.attrs[REFERENCE_DATES] = {weekly_feed.name: overrides}
    write_cached_counts(counts, cache, weekly_feed, overrides)
    pd.testing.assert_frame_equal(read_cached_counts(cache, weekly_feed, overrides), counts)

    # Simulate a parquet reader/writer that does not preserve pandas attrs.
    table = pq.read_table(cache)
    metadata = dict(table.schema.metadata)
    metadata.pop(b"pandas", None)
    metadata.pop(b"PANDAS_ATTRS", None)
    pq.write_table(table.replace_schema_metadata(metadata), cache)
    hit = read_cached_counts(cache, weekly_feed, overrides)
    assert hit is not None
    pd.testing.assert_frame_equal(hit, counts)
    assert hit.attrs[REFERENCE_DATES] == counts.attrs[REFERENCE_DATES]
    assert read_cached_counts(cache, weekly_feed, {"weekday": "2026-01-07"}) is None

    counts.to_parquet(cache, index=False)
    assert read_cached_counts(cache, weekly_feed, overrides) is None
    counts.attrs.clear()
    write_cached_counts(counts, cache, weekly_feed, overrides)
    assert read_cached_counts(cache, weekly_feed, overrides) is None


def test_france_loader_retains_dates_for_feeds_active_on_shared_weekday(weekly_feed: Path) -> None:
    write_feed(weekly_feed.parent / "second.zip", {
        "calendar_dates": "service_id,date,exception_type\ns,20260203,1\n",
        "trips": "route_id,service_id,trip_id\nr,s,t\n",
        "stop_times": "trip_id,stop_id,departure_time\nt,A,08:00:00\n",
        "routes": "route_id,route_type\nr,3\n",
        "stops": "stop_id,stop_lat,stop_lon\nA,48.85,2.35\n",
    })
    _, result, meta = merge_nap_feeds(weekly_feed.parent, mode="bus")
    assert stop_counts(result) == {f"weekly:{stop}": counts for stop, counts in EXPECTED.items()}
    assert result.attrs["gtfs_reference_dates"] == meta["gtfs_reference_dates"] == {
        "weekly.zip": {"weekday": "2026-01-06", "saturday": "2026-01-10", "sunday": "2026-01-11"},
    }
    assert meta["feed_selection"]["second.zip"]["reason"] == "inactive_on_shared_reference_weekday"


def test_calendar_dates_only_skips_holiday_and_maximises_trips(tmp_path: Path) -> None:
    feed = write_feed(tmp_path / "dates-only.zip", {
        "calendar_dates": (
            "service_id,date,exception_type\n"
            "heavy,20260101,1\nlight,20260106,1\nheavy,20260107,1\nmedium,20260108,1\n"
        ),
        "trips": "service_id,trip_id\nlight,1\nheavy,2\nheavy,3\nheavy,4\nmedium,5\nmedium,6\n",
        "stop_times": (
            "trip_id,stop_id,departure_time\n"
            "1,A,19:00:00\n2,A,08:00:00\n3,A,26:00:00\n4,B,09:00:00\n"
            "5,A,19:00:00\n6,A,20:00:00\n"
        ),
    })
    result = load_tfi_stop_times_sample(feed)
    assert result.attrs["gtfs_reference_dates"]["dates-only.zip"]["weekday"] == "2026-01-07"
    assert stop_counts(result) == {
        "A": {"weekday": 2, "evening": 1, "sunday": None},
        "B": {"weekday": 1, "evening": 0, "sunday": None},
    }  # no Sunday reference date: NULL, not 0


def test_reference_override_honours_range_edges(
    weekly_feed: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AEQUITAS_GTFS_REFERENCE_DATES", '{"weekly.zip":{"weekday":"2026-01-05"}}')
    feed = with_dublin_stops(weekly_feed)
    monday = load_tfi_stop_times_sample(feed)
    assert stop_counts(monday) == {
        "A": {"weekday": 1, "evening": 1, "sunday": 2},
        "B": {"weekday": 0, "evening": 0, "sunday": 1},
        "C": {"weekday": 0, "evening": 0, "sunday": 1},
    }
    monkeypatch.setenv("AEQUITAS_GTFS_REFERENCE_DATES", '{"weekly.zip":{"weekday":"2026-01-07"}}')
    wednesday = load_tfi_stop_times_sample(feed)
    assert stop_counts(wednesday) == {
        "A": {"weekday": 2, "evening": 0, "sunday": 2},
        "B": {"weekday": 2, "evening": 2, "sunday": 1},
        "C": {"weekday": 0, "evening": 0, "sunday": 1},
    }


def test_england_route_frequency_uses_same_weekday(weekly_feed: Path, tmp_path: Path) -> None:
    bods = tmp_path / "bods"
    bods.mkdir()
    weekly_feed.rename(bods / "bods_gtfs_all.zip")
    pd.DataFrame({"route_id": ["r"], "primary_region": ["london"]}).to_parquet(
        tmp_path / "route_geometries.parquet",
    )
    result = compute_route_trip_frequency(PipelineConfig(raw_dir=tmp_path, audit_dir=tmp_path))
    assert result.set_index("route_id")["n_trips_per_day"].to_dict() == {"r": 3}
    assert result.attrs["gtfs_reference_dates"]["bods_gtfs_all.zip"]["weekday"] == "2026-01-06"


@pytest.mark.parametrize(("route_id", "stored_id"), [("NA", "NA"), ("007", "007"), ("7", 7)])
def test_england_route_frequency_joins_literal_ids(
    tmp_path: Path, route_id: str, stored_id: str | int,
) -> None:
    bods = tmp_path / "bods"
    bods.mkdir()
    write_feed(bods / "bods_gtfs_all.zip", {
        "calendar_dates": "service_id,date,exception_type\n001,20260106,1\n",
        "trips": f"route_id,service_id,trip_id\n{route_id},001,NA\n",
        "routes": f"route_id,route_type\n{route_id},3\n",
    })
    pd.DataFrame({"route_id": [stored_id], "primary_region": ["London"]}).to_parquet(
        tmp_path / "route_geometries.parquet",
    )
    result = compute_route_trip_frequency(PipelineConfig(raw_dir=tmp_path, audit_dir=tmp_path))
    assert result[["route_id", "n_trips_per_day", "primary_region"]].to_dict("records") == [
        {"route_id": route_id, "n_trips_per_day": 1, "primary_region": "London"},
    ]


def test_england_processed_quality_keeps_sunday_only_stops(
    weekly_feed: Path, tmp_path: Path,
) -> None:
    bods = tmp_path / "bods"
    bods.mkdir()
    with ZipFile(weekly_feed) as zf:
        files = {Path(name).stem: zf.read(name).decode() for name in zf.namelist()}
    files["stops"] = "stop_id,stop_lat,stop_lon\nNA,51.5,-0.1\nB,51.5,-0.11\nC,51.6,-0.1\n"
    files["stop_times"] = files["stop_times"].replace(",A,", ",NA,")
    write_feed(bods / "bods_gtfs_all.zip", files)
    boundaries = tmp_path / "boundaries"
    boundaries.mkdir()
    gpd.GeoDataFrame(
        {"LSOA21CD": ["A01", "A02"]},
        geometry=[box(-0.2, 51.4, 0, 51.55), box(-0.2, 51.55, 0, 51.7)],
        crs="EPSG:4326",
    ).to_file(boundaries / "lsoa_2021_england_buc.geojson", driver="GeoJSON")

    cfg = PipelineConfig(raw_dir=tmp_path, audit_dir=tmp_path)
    pd.DataFrame({"stop_id": ["A"], "n_trips": [99]}).to_parquet(tmp_path / "stop_headways.parquet")
    result = compute_service_quality(cfg).set_index("lsoa_code")
    assert result.loc["A01", "total_weekday_departures"] == 4
    assert result["total_sunday_departures"].to_dict() == {"A01": 3, "A02": 1}
    processed = tmp_path / "lsoa_service_quality.parquet"
    result.to_parquet(processed)
    assert pd.read_parquet(processed).attrs["gtfs_reference_dates"] == {
        "bods_gtfs_all.zip": {
            "weekday": "2026-01-06", "saturday": "2026-01-10", "sunday": "2026-01-11",
        },
    }


@pytest.mark.parametrize("country", ["ireland", "netherlands", "france"])
def test_country_processed_parquet_retains_reference_dates(weekly_feed: Path, country: str) -> None:
    if country == "ireland":
        lat, lon, code = 53.35, -6.26, "sa_code"
        service = load_tfi_stop_times_sample(with_dublin_stops(weekly_feed))
        build, write, key = build_ireland_areas, write_ie_processed, "sa_table"
    elif country == "netherlands":
        lat, lon, code = 52.09, 5.12, "buurt_code"
        service = load_ovapi_stop_times(weekly_feed)
        build, write, key = build_nl_areas, write_nl_processed, "buurt_table"
    else:
        lat, lon, code = 48.85, 2.35, "iris_code"
        _, service, _ = merge_nap_feeds(weekly_feed.parent, mode="bus")
        build, write, key = build_fr_areas, write_fr_processed, "iris_table"
    area = pd.DataFrame({
        code: ["area1"], "lat": [lat], "lon": [lon], "population": [100],
        "stedelijkheid": [1], "density_level": [1],
    })
    stops = pd.DataFrame({
        "stop_id": ["weekly:A" if country == "france" else "A"],
        "stop_lat": [lat], "stop_lon": [lon],
    })
    built = build(areas=area, stops=stops, stop_times=service)
    kwargs = {} if country == "ireland" else {"mode": "bus"}
    paths = write(built, weekly_feed.parent, **kwargs)
    restored = pd.read_parquet(paths[key])
    counts = restored.loc[0, ["weekday_trips", "evening_trips", "sunday_trips"]]
    assert counts.tolist() == [3, 1, 2]
    assert restored.attrs["gtfs_reference_dates"] == {
        "weekly.zip": {"weekday": "2026-01-06", "saturday": "2026-01-10", "sunday": "2026-01-11"},
    }


def test_england_precompute_reads_regenerated_service_parquets(tmp_path: Path) -> None:
    from aequitas.warehouse.precompute import _load_sources

    cfg = PipelineConfig(audit_dir=tmp_path / "audit", processed_dir=tmp_path / "processed")
    cfg.audit_dir.mkdir()
    cfg.processed_dir.mkdir()
    pd.DataFrame({"lsoa_cd": ["A"], "region": ["London"], "trips_per_capita": [0.1]}).to_parquet(
        cfg.processed_dir / "lsoa_policy_synthesis.parquet",
    )
    pd.DataFrame({"lsoa_cd": ["A"]}).to_parquet(cfg.processed_dir / "lsoa_equity_metrics.parquet")
    for folder, value in ((cfg.audit_dir, 99), (cfg.processed_dir, 3)):
        pd.DataFrame({"lsoa_code": ["A"], "total_weekday_departures": [value]}).to_parquet(
            folder / "lsoa_service_quality.parquet",
        )
        pd.DataFrame({"route_id": ["r"], "n_trips_per_day": [value]}).to_parquet(
            folder / "route_trip_frequency.parquet",
        )

    sources = _load_sources(cfg)
    assert sources is not None
    assert sources.service_quality_df["total_weekday_departures"].tolist() == [3]
    assert sources.route_trip_frequency_df["n_trips_per_day"].tolist() == [3]


def test_reference_dates_skip_zero_trip_days_and_maximise_coverage(tmp_path: Path) -> None:
    feed = write_feed(tmp_path / "seasonal.zip", {
        "calendar": (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            "work,1,1,1,1,1,0,0,20260101,20261231\n"
            "weekend,0,0,0,0,0,0,1,20261206,20261227\n"
        ),
        "calendar_dates": "service_id,date,exception_type\nwork,20260103,2\nbonus,20261213,1\n",
        "trips": "service_id,trip_id\nwork,w\nweekend,s\nbonus,b\n",
        "stop_times": "trip_id,stop_id,departure_time\nw,A,08:00:00\ns,A,09:00:00\nb,A,10:00:00\n",
    })
    result = load_tfi_stop_times_sample(feed)
    dates = result.attrs["gtfs_reference_dates"][feed.name]
    assert dates["sunday"] == "2026-12-13"
    assert dates["saturday"] is None
    assert result.attrs["gtfs_reference_date_reasons"][feed.name]["saturday"] == "no_active_trips"
    assert stop_counts(result)["A"]["sunday"] == 2


def test_bods_chunks_reduce_duplicate_minutes_before_calculating_headways(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    feed = write_feed(tmp_path / "duplicates.zip", {
        "calendar_dates": "service_id,date,exception_type\ns,20260106,1\n",
        "trips": "service_id,trip_id\ns,t\n",
        "stop_times": (
            "trip_id,stop_id,departure_time\n"
            + "t,A,08:00:00\nt,A,08:30:00\n" * 200
            + "t,A,\n"  # untimed with no timed stop after it: not placed, not counted
        ),
    })
    count_keys = []
    compute_stats = service_quality._compute_headway_stats

    def track_reduction(departures: Mapping[int, int]) -> dict:
        count_keys.append(len(departures))
        return compute_stats(departures)

    monkeypatch.setattr(service_quality, "_compute_headway_stats", track_reduction)
    chunked = _stream_stop_times(feed, chunk_size=7)
    unchunked = _stream_stop_times(feed, chunk_size=1000)
    pd.testing.assert_frame_equal(chunked, unchunked)
    assert chunked.loc[0, ["n_trips", "n_am_peak", "mean_headway_min"]].tolist() == [400, 400, 30]
    assert max(count_keys) == 2


def test_netherlands_liberation_day_excluded_only_in_lustrum_years() -> None:
    years = (2026, 2027, 2030)
    observed = [date(year, 5, 5) in public_holidays("netherlands", year) for year in years]
    assert observed == [False, False, True]


@pytest.mark.parametrize("exact_times", [0, 1])
def test_frequency_templates_expand_at_shifted_stop_times_in_all_four_countries(
    tmp_path: Path, exact_times: int,
) -> None:
    bods = tmp_path / "bods"
    bods.mkdir()
    feed = write_feed(bods / "bods_gtfs_all.zip", {
        "calendar_dates": "service_id,date,exception_type\ns,20260106,1\n",
        "trips": "route_id,service_id,trip_id\nr,s,t\n",
        "frequencies": (
            "trip_id,start_time,end_time,headway_secs,exact_times\n"
            f"t,08:00:00,10:00:00,600,{exact_times}\n"
        ),
        "stop_times": (
            "trip_id,stop_id,stop_sequence,departure_time\n"
            "t,B,10,10:30:00\nt,A,2,01:00:00\n"
        ),
        "routes": "route_id,route_type\nr,3\n",
        "stops": "stop_id,stop_lat,stop_lon\nA,48.85,2.35\nB,48.86,2.35\n",
    })
    expected = {
        "A": {"weekday": 12, "evening": 0, "sunday": 0},
        "B": {"weekday": 12, "evening": 3, "sunday": 0},
    }
    unknown_sunday = {stop: {**row, "sunday": None} for stop, row in expected.items()}
    assert stop_counts(load_tfi_stop_times_sample(with_dublin_stops(feed))) == unknown_sunday
    assert stop_counts(load_ovapi_stop_times(feed)) == unknown_sunday
    _, france, _ = merge_nap_feeds(bods, mode="bus")
    assert stop_counts(france) == {f"{feed.stem}:{stop}": row for stop, row in expected.items()}
    england = _stream_stop_times(feed, chunk_size=1).set_index("stop_id")
    columns = ["n_trips", "first_dep", "last_dep", "median_headway_min"]
    assert england.loc["A", columns].tolist() == [12, 480, 590, 10]
    assert england.loc["B", "n_evening"] == 6
    pd.DataFrame({"route_id": ["r"]}).to_parquet(tmp_path / "route_geometries.parquet")
    routes = compute_route_trip_frequency(PipelineConfig(raw_dir=tmp_path, audit_dir=tmp_path))
    assert routes.set_index("route_id")["n_trips_per_day"].to_dict() == {"r": 12}


def test_england_december_uses_statutory_boxing_day_substitute(tmp_path: Path) -> None:
    december = {day for day in public_holidays("england", 2026) if day.month == 12}
    assert december == {date(2026, 12, 25), date(2026, 12, 28)}
    feed = write_feed(tmp_path / "boxing.zip", {
        "calendar_dates": (
            "service_id,date,exception_type\ns,20261226,1\ns,20261228,1\ns,20261229,1\n"
        ),
        "trips": "service_id,trip_id\ns,t\n",
    })
    with ZipFile(feed) as zf:
        flags = load_trip_flags(zf, read_trips(feed), country="england")
    assert flags.attrs["gtfs_reference_dates"][feed.name] == {
        "weekday": "2026-12-29", "saturday": "2026-12-26", "sunday": None,
    }


def test_france_national_date_maximises_feeds_then_trips_and_persists_dates(
    tmp_path: Path,
) -> None:
    for feed, services in {
        "a": [("20260106", 4), ("20260107", 1), ("20260108", 2)],
        "b": [("20260107", 1)],
        "c": [("20260108", 1)],
    }.items():
        write_feed(tmp_path / f"{feed}.zip", {
            "calendar_dates": "service_id,date,exception_type\n" + "".join(
                f"{day},{day},1\n" for day, _ in services
            ),
            "trips": "route_id,service_id,trip_id\n" + "".join(
                f"r,{day},{day}-{i}\n" for day, count in services for i in range(count)
            ),
            "stop_times": "trip_id,stop_id,departure_time\n" + "".join(
                f"{day}-{i},A,08:00:00\n" for day, count in services for i in range(count)
            ),
            "routes": "route_id,route_type\nr,3\n",
            "stops": "stop_id,stop_lat,stop_lon\nA,48.85,2.35\n",
        })
    stops, service, meta = merge_nap_feeds(tmp_path, mode="bus")
    assert service.set_index("stop_id")["weekday"].to_dict() == {"a:A": 2, "c:A": 1}
    assert meta["gtfs_national_reference_dates"]["weekday"] == "2026-01-08"
    assert meta["feed_selection"]["b.zip"]["reason"] == "inactive_on_shared_reference_weekday"
    areas = pd.DataFrame({
        "iris_code": ["area"], "lat": [48.85], "lon": [2.35], "population": [100],
        "density_level": [1],
    })
    built = build_fr_areas(areas=areas, stops=stops, stop_times=service)
    paths = write_fr_processed(built, tmp_path, mode="bus")
    saved = loads(paths["gtfs_provenance"].read_text())
    assert saved["gtfs_national_reference_dates"]["weekday"] == "2026-01-08"
    assert {feed: dates["weekday"] for feed, dates in saved["gtfs_reference_dates"].items()} == {
        "a.zip": "2026-01-08", "c.zip": "2026-01-08",
    }


def test_nl_pack_shares_large_members_across_both_modes(tmp_path, monkeypatch):
    from collections import Counter

    from aequitas.netherlands import pipeline

    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(tmp_path))
    feed = tmp_path / "test.zip"
    write_feed(feed, {
        "routes": "route_id,route_type,agency_id\nb,3,a\nr,2,a\n",
        "agency": "agency_id,agency_name\na,Agency\n",
        "stops": "stop_id,stop_lat,stop_lon\ns,52,5\nt,52,5\n",
        "trips": "trip_id,route_id,service_id,shape_id\n01,b,w,x\n1,r,w,x\n",
        "stop_times": "trip_id,stop_id,departure_time\n01,s,18:59:59\n1,t,19:00:00\n",
        "shapes": "shape_id,shape_dist_traveled\nx,500\n",
        "calendar_dates": "service_id,date,exception_type\nw,20260106,1\n",
    })
    areas = pd.DataFrame({
        "buurt_code": ["BU1"], "lat": [52.0], "lon": [5.0], "population": [100],
        "region": ["utrecht"], "stedelijkheid": [1],
    })
    monkeypatch.setattr(pipeline, "ovapi_gtfs_path", lambda raw: feed)
    monkeypatch.setattr(pipeline, "_load_buurt_geometry", lambda path: areas)
    opens = Counter()
    original_open = ZipFile.open

    def counted(zf, member, *args, **kwargs):
        if zf.filename == str(feed):
            opens[member] += 1
        return original_open(zf, member, *args, **kwargs)

    monkeypatch.setattr(ZipFile, "open", counted)
    with pytest.raises(RuntimeError, match="not census-scale"):
        pipeline.run_netherlands_pack(skip_download=True)
    for name in ("trips", "stop_times", "shapes", "calendar_dates"):
        assert opens[name + ".txt"] == 1
    for mode, trips in (("bus", 1), ("all", 2)):
        output = tmp_path / "processed" / "netherlands" / f"buurt_table_{mode}.parquet"
        assert pd.read_parquet(output).weekday_trips.tolist() == [trips]
