"""Synthetic regression tests for Netherlands WP-1 prerequisite bugfixes."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import duckdb
import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from shapely.geometry import Polygon

from aequitas.core.config import PipelineConfig
from aequitas.core.gtfs_tables import feed_tables
from aequitas.netherlands.bands import write_netherlands_bands
from aequitas.netherlands.pipeline import (
    _cbs_national_population,
    _load_buurt_geometry,
    _load_kerncijfers,
    check_population_conservation,
)
from aequitas.netherlands.process import build_nl_areas, write_processed
from aequitas.netherlands.warehouse import build_netherlands_warehouse


def test_bug1_no_double_count_or_density_column_and_conservation(tmp_path: Path) -> None:
    """Population ignores density/non-buurt rows and enforces CBS national conservation."""
    # 1. Mixed SoortRegio_2 rows in Kerncijfers must keep only Buurt rows.
    kern_path = tmp_path / "kerncijfers_86165NED.parquet"
    pd.DataFrame(
        {
            "WijkenEnBuurten": ["NL00", "GM0363", "WK036300", "BU03630001", "BU03630002"],
            "SoortRegio_2": ["Land      ", "Gemeente  ", "Wijk      ", "Buurt     ", "Buurt     "],
            "Codering_3": ["NL00", "GM0363", "WK036300", "BU03630001", "BU03630002"],
            "AantalInwoners_5": [17_942_942, 900_000, 100_000, 2_000, 3_000],
            "MateVanStedelijkheid_120": [2, 1, 1, 1, -99997],
        }
    ).to_parquet(kern_path, index=False)

    kern = _load_kerncijfers(kern_path)
    assert kern["buurt_code"].tolist() == ["BU03630001", "BU03630002"]
    assert float(kern["population"].sum()) == 5_000.0
    assert pd.isna(kern.loc[kern["buurt_code"] == "BU03630002", "stedelijkheid"].iloc[0])
    assert _cbs_national_population(kern_path) == 17_942_942.0

    # 2. WijkBuurtkaart gpkg with density column before aantal_inwoners must pick aantal_inwoners.
    gpkg_path = tmp_path / "wijkenbuurten_2024_v2.gpkg"
    poly = Polygon([(4.89, 52.37), (4.90, 52.37), (4.90, 52.38), (4.89, 52.38)])
    gdf = gpd.GeoDataFrame(
        {
            "buurtcode": ["BU03840208", "BU03840209"],
            "buurtnaam": ["Studentenflats", "Waterbuurt"],
            "water": ["NEE", "JA"],
            "bevolkingsdichtheid_inwoners_per_km2": [56_582, 0],
            "aantal_inwoners": [1_075, 0],
            "stedelijkheid_adressen_per_km2": [2, -99997],
        },
        geometry=[poly, poly],
        crs="EPSG:4326",
    )
    gdf.to_file(gpkg_path, layer="buurten", driver="GPKG")
    wb_zip = tmp_path / "WijkBuurtkaart_2024_v2.zip"
    with ZipFile(wb_zip, "w") as zf:
        zf.write(gpkg_path, arcname="wijkenbuurten_2024_v2.gpkg")

    geom = _load_buurt_geometry(wb_zip)
    assert geom["buurt_code"].tolist() == ["BU03840208"]
    assert float(geom["population"].iloc[0]) == 1_075.0

    # 3. Conservation check passes within tolerance and fails on 45.1M or bad delta.
    check_population_conservation(17_942_915.0, 17_942_942.0)
    with pytest.raises(RuntimeError, match="17M–19M"):
        check_population_conservation(45_139_610.0, 17_942_942.0)
    with pytest.raises(RuntimeError, match="conservation"):
        check_population_conservation(17_100_000.0, 17_942_942.0)


def test_bug2_null_ses_stays_null_end_to_end(tmp_path: Path) -> None:
    """Null SES buurten remain NULL/NA through areas, bands parquet, and warehouse tables."""
    n_valid = 12
    n_null = 3
    n = n_valid + n_null
    areas = pd.DataFrame(
        {
            "buurt_code": [f"BU0000{i:04d}" for i in range(n)],
            "name": [f"Buurt {i}" for i in range(n)],
            "lat": [52.3 + i * 0.001 for i in range(n)],
            "lon": [4.9 + i * 0.001 for i in range(n)],
            "population": [1000.0] * n,
            "region": ["noord-holland"] * n,
            "stedelijkheid": [2] * n,
            "area_km2": [1.0] * n,
            "ses_score": [float(i - 5) * 0.1 for i in range(n_valid)] + [np.nan] * n_null,
        }
    )
    stops = pd.DataFrame({"stop_id": ["s1"], "stop_lat": [52.301], "stop_lon": [4.901]})
    stop_times = pd.DataFrame(
        {"stop_id": ["s1"], "weekday": [10], "evening": [2], "sunday": [4]}
    )
    built = build_nl_areas(areas=areas, stops=stops, stop_times=stop_times)

    null_mask = built["ses_score"].isna()
    assert int(null_mask.sum()) == n_null
    assert built.loc[null_mask, "ses_decile"].isna().all()
    assert built.loc[null_mask, "imd_decile"].isna().all()
    assert built.loc[null_mask, "hp_decile"].isna().all()

    cfg = PipelineConfig(project_root=tmp_path, processed_dir=tmp_path / "processed")
    write_processed(built, cfg.processed_dir, mode="bus")
    bands_path = write_netherlands_bands(cfg)
    assert bands_path is not None
    bands = pd.read_parquet(bands_path)
    null_codes = set(built.loc[null_mask, "buurt_code"])
    bands_null = bands[bands["lsoa"].isin(null_codes)]
    assert len(bands_null) == n_null
    assert bands_null["imd_decile"].isna().all()
    assert not (bands_null["imd_decile"] == 0).any()
    assert not (bands_null["imd_decile"] == 5).any()

    db_path = tmp_path / "nl.duckdb"
    build_netherlands_warehouse({"bus": built}, db_path, stops_by_mode={"bus": stops})
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        for table in ("lsoa_demographics", "lsoa_service_quality"):
            row = con.execute(
                f"""
                SELECT
                    COUNT(*) FILTER (WHERE ses_score IS NULL) AS n_null_ses,
                    COUNT(*) FILTER (WHERE ses_score IS NULL AND ses_decile IS NOT NULL) AS bad_ses,
                    COUNT(*) FILTER (WHERE ses_score IS NULL AND imd_decile IS NOT NULL) AS bad_imd,
                    COUNT(*) FILTER (WHERE ses_score IS NULL AND hp_decile IS NOT NULL) AS bad_hp
                FROM {table}
                """
            ).fetchone()
            assert row == (n_null, 0, 0, 0)
        cent_row = con.execute(
            "SELECT COUNT(*) FILTER (WHERE imd_decile IS NULL) FROM lsoa_centroids"
        ).fetchone()
        assert cent_row == (n_null,)
    finally:
        con.close()


def test_bug3_duckdb_sequential_lifecycle_and_nullable_register(tmp_path: Path) -> None:
    """feed_tables closes before warehouse build; nullable/mixed columns register without crash."""
    gtfs_zip = tmp_path / "gtfs-nl.zip"
    with ZipFile(gtfs_zip, "w") as zf:
        zf.writestr("trips.txt", "route_id,service_id,trip_id\nr1,s1,t1\n")
        zf.writestr(
            "stop_times.txt",
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence\nt1,08:00:00,08:00:00,st1,1\n",
        )

    with feed_tables(gtfs_zip) as store:
        with ZipFile(gtfs_zip) as zf:
            store.text_table(zf, "trips.txt")
            store.stop_times(zf, "stop_times.txt")
        db_ref = store.db

    # Connection inside feed_tables must be closed after exiting context manager.
    with pytest.raises(duckdb.ConnectionException):
        db_ref.execute("SELECT 1")

    areas = pd.DataFrame(
        {
            "buurt_code": ["BU00000001", "BU00000002"],
            "sa_code": ["BU00000001", "BU00000002"],
            "lsoa_code": ["BU00000001", "BU00000002"],
            "name": ["Alpha", None],
            "lat": [52.37, 52.38],
            "lon": [4.90, 4.91],
            "population": [1200.0, 800.0],
            "region": ["noord-holland", "groningen"],
            "urban_rural": ["urban", "rural"],
            "stedelijkheid": [1, 5],
            "ses_decile": pd.array([3, pd.NA], dtype="Int64"),
            "ses_score": [0.1, np.nan],
            "hp_decile": pd.array([3, pd.NA], dtype="Int64"),
            "hp_relative": [0.1, np.nan],
            "imd_decile": pd.array([3, pd.NA], dtype="Int64"),
            "imd_score": [0.1, np.nan],
            "stop_count": pd.array([4, 0], dtype="Int64"),
            "within_400m": pd.array([True, False], dtype="boolean"),
            "sqi": [60.0, 0.0],
            "weekday_trips": pd.array([20, pd.NA], dtype="Int64"),
            "evening_trips": pd.array([5, pd.NA], dtype="Int64"),
            "sunday_trips": pd.array([4, pd.NA], dtype="Int64"),
            "evening_isolated": pd.array([False, pd.NA], dtype="boolean"),
            "sunday_desert": pd.array([False, pd.NA], dtype="boolean"),
            "no_service": pd.array([False, True], dtype="boolean"),
            "trips_per_capita": [0.02, np.nan],
            "stops_per_1k": [3.3, 0.0],
            "sfca_score_norm": [1.0, 0.0],
            "area_km2": [0.5, 2.0],
            "nearest_stop_m": [120.0, 900.0],
        }
    )
    # Mixed-type object columns (int, str, NaN) like raw OVapi stops.txt.
    stops = pd.DataFrame(
        {
            "stop_id": ["st1", 2],
            "stop_lat": [52.37, 52.38],
            "stop_lon": [4.90, 4.91],
            "stop_name": ["Centraal", None],
            "zone_id": [1001, "NL:Z:2"],
        }
    )

    dest = tmp_path / "aequitas_netherlands.duckdb"
    written = build_netherlands_warehouse(
        {"bus": areas, "all": areas},
        dest,
        extras_by_mode={
            "bus": {"mode": "bus", "hhi": 1000.0, "n_agencies": 2, "n_routes": 5, "agencies": [], "stops_per_route": [4]},
            "all": {"mode": "all", "hhi": 1000.0, "n_agencies": 2, "n_routes": 5, "agencies": [], "stops_per_route": [4]},
        },
        stops_by_mode={"bus": stops, "all": stops},
    )
    assert written == dest
    assert not dest.with_suffix(".duckdb.tmp").exists()

    # Reopening immediately must succeed cleanly.
    con = duckdb.connect(str(dest), read_only=True)
    try:
        assert con.execute("SELECT COUNT(*) FROM lsoa_demographics").fetchone() == (2,)
        assert con.execute("SELECT COUNT(*) FROM naptan_stops").fetchone() == (2,)
        assert con.execute("SELECT evening_isolated FROM lsoa_demographics WHERE buurt_code='BU00000002'").fetchone() == (None,)
    finally:
        con.close()


def test_conservation_tolerance_half_percent() -> None:
    """Population conservation fails above 0.5% delta and passes at <= 0.5%."""
    check_population_conservation(17_860_000.0, 17_942_942.0)  # ~0.46% <= 0.5%
    with pytest.raises(RuntimeError, match="conservation"):
        check_population_conservation(17_800_000.0, 17_942_942.0)  # ~0.80% > 0.5%


def test_kerncijfers_dutch_statline_titles(tmp_path: Path) -> None:
    """StatLine Dutch titles 'Aantal inwoners' and 'Mate van stedelijkheid' are matched."""
    kern_path = tmp_path / "kerncijfers_statline.parquet"
    pd.DataFrame(
        {
            "Wijken en buurten": ["NL00", "BU03630001", "BU03630002"],
            "Soort regio": ["Land", "Buurt", "Buurt"],
            "Aantal inwoners": [17_942_942, 1_500, 2_500],
            "Mate van stedelijkheid": [2, 1, 4],
        }
    ).to_parquet(kern_path, index=False)

    kern = _load_kerncijfers(kern_path)
    assert kern["buurt_code"].tolist() == ["BU03630001", "BU03630002"]
    assert kern["population"].tolist() == [1_500.0, 2_500.0]
    assert kern["stedelijkheid"].tolist() == [1.0, 4.0]
    assert _cbs_national_population(kern_path) == 17_942_942.0


def test_kerncijfers_dot_sentinel_coerced_to_na(tmp_path: Path) -> None:
    """CBS '.' suppressed sentinel coerces to NA without crashing."""
    kern_path = tmp_path / "kerncijfers_86165NED.parquet"
    pd.DataFrame(
        {
            "WijkenEnBuurten": ["NL00", "BU03630001", "BU03630002"],
            "SoortRegio_2": ["Land", "Buurt", "Buurt"],
            "AantalInwoners_5": ["17942942", "1200", "."],
            "MateVanStedelijkheid_120": ["2", ".", "3"],
        }
    ).to_parquet(kern_path, index=False)

    kern = _load_kerncijfers(kern_path)
    assert kern["buurt_code"].tolist() == ["BU03630001", "BU03630002"]
    assert kern.loc[kern["buurt_code"] == "BU03630001", "population"].iloc[0] == 1_200.0
    assert pd.isna(kern.loc[kern["buurt_code"] == "BU03630002", "population"].iloc[0])
    assert pd.isna(kern.loc[kern["buurt_code"] == "BU03630001", "stedelijkheid"].iloc[0])
    assert _cbs_national_population(kern_path) == 17_942_942.0


def test_kerncijfers_85984ned_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """_run_netherlands_pack falls back to kerncijfers_85984NED.parquet when 86165NED is absent."""
    from contextlib import contextmanager
    import aequitas.netherlands.pipeline as nl_pipe

    raw_nl = tmp_path / "raw" / "netherlands"
    raw_nl.mkdir(parents=True)
    pd.DataFrame(
        {
            "WijkenEnBuurten": ["NL00", "BU03630001"],
            "SoortRegio_2": ["Land", "Buurt"],
            "AantalInwoners_5": [17_942_942, 17_900_000],
            "MateVanStedelijkheid_120": [2, 1],
        }
    ).to_parquet(raw_nl / "kerncijfers_85984NED.parquet", index=False)
    wb = raw_nl / "WijkBuurtkaart_2024_v2.zip"
    wb.write_bytes(b"stub")
    gtfs = tmp_path / "raw" / "ovapi" / "gtfs-nl.zip"
    gtfs.parent.mkdir(parents=True)
    gtfs.write_bytes(b"stub")

    class _StopAfterGeo(RuntimeError):
        pass

    monkeypatch.setattr(nl_pipe, "ovapi_gtfs_path", lambda _raw: gtfs)
    monkeypatch.setattr(
        nl_pipe,
        "_load_buurt_geometry",
        lambda _wb: pd.DataFrame(
            {
                "buurt_code": ["BU03630001"],
                "name": ["Centrum"],
                "lat": [52.37],
                "lon": [4.90],
                "area_km2": [1.0],
                "population": [100.0],
                "region": ["noord-holland"],
                "stedelijkheid": [np.nan],
            }
        ),
    )

    @contextmanager
    def _stop_feed(_zip):
        raise _StopAfterGeo("fallback verified")
        yield

    monkeypatch.setattr(nl_pipe, "feed_tables", _stop_feed)
    cfg = PipelineConfig(project_root=tmp_path, raw_dir=tmp_path / "raw", processed_dir=tmp_path / "processed")
    with pytest.raises(_StopAfterGeo):
        nl_pipe._run_netherlands_pack(cfg, skip_download=True)
