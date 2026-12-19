"""Reach writer on a tiny mocked network — no England PBF in CI."""

import hashlib
import json
import os
from datetime import UTC, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from aequitas.analytics.reach import (
    META_NAME,
    R5_UNREACHABLE,
    ReachIntegrityReason,
    StaticMinuteEngine,
    checkpoint_reach,
    clip_destinations,
    count_within_cutoffs,
    counts_from_minute_values,
    read_reach_checkpoint,
    validate_reach_frame,
    write_reach_from_engine,
)


def test_departure_from_gtfs_uses_feed_start_date(tmp_path):
    import zipfile

    from aequitas.analytics.reach import departure_from_gtfs

    gtfs = tmp_path / "feed.zip"
    with zipfile.ZipFile(gtfs, "w") as zf:
        zf.writestr(
            "feed_info.txt",
            "feed_publisher_name,feed_start_date,feed_end_date\nBODS,20260924,20270801\n",
        )
    dep = departure_from_gtfs(gtfs)
    assert dep is not None
    assert dep.year == 2026 and dep.month == 9 and dep.day == 24
    assert dep.hour == 8
    assert departure_from_gtfs(tmp_path / "missing.zip") is None


def test_clip_keeps_destination_inside_buffer_and_drops_outside():
    origins = pd.DataFrame({"lat": [52.5, 52.5], "lon": [-1.9, -1.9]})
    destinations = pd.DataFrame(
        {
            "dest_id": ["inside", "outside"],
            "lat": [52.5, 60.0],
            "lon": [-1.9, -1.9],
        }
    )
    kept = clip_destinations(destinations, origins, buffer_km=40)
    assert set(kept["dest_id"]) == {"inside"}


def test_counts_from_minute_values_drops_unreachable():
    counts = counts_from_minute_values([10, 20, 40, 50, R5_UNREACHABLE, -1])
    assert counts == {"t_15": 1, "t_30": 2, "t_45": 3}


def test_counts_from_minute_values_zeroes_matching_id():
    counts = counts_from_minute_values([90], dest_ids=["E1"], origin_id="E1")
    assert counts["t_15"] == 1


def test_count_within_cutoffs():
    s = pd.Series([5, 15, 30, 45, 90, None, -1])
    c = count_within_cutoffs(s)
    assert c["t_15"] == 2
    assert c["t_30"] == 3
    assert c["t_45"] == 4


def test_write_reach_tiny_fixture(tmp_path):
    origins = pd.DataFrame({"lsoa": ["E01000001", "E01000002", "E01000003"]})
    dests = pd.DataFrame({"dest_id": ["j1", "j2", "j3"]})
    matrix = pd.DataFrame(
        {
            "origin_id": [
                "E01000001",
                "E01000001",
                "E01000001",
                "E01000002",
                "E01000002",
                "E01000002",
                "E01000003",
                "E01000003",
                "E01000003",
            ],
            "dest_id": ["j1", "j2", "j3"] * 3,
            "minutes": [10, 20, 40, 12, 35, 80, 50, 55, 60],
        }
    )
    out = write_reach_from_engine(
        origins,
        dests,
        StaticMinuteEngine(matrix),
        dest_type="jobs",
        region="E12000005",
        departure=datetime(2024, 6, 11, 8, 0, tzinfo=timezone.utc),
    )
    assert len(out) == 3
    row1 = out.set_index("lsoa").loc["E01000001"]
    assert int(row1["t_15"]) == 1
    assert int(row1["t_30"]) == 2
    assert int(row1["t_45"]) == 3
    issues = validate_reach_frame(out, expected_lsoas=3)
    assert issues == []
    path = tmp_path / "lsoa_access_times.parquet"
    out.to_parquet(path, index=False)
    assert path.exists()


@pytest.mark.parametrize("country", ["england", "ireland", "netherlands"])
@pytest.mark.parametrize("uses_destination_counter", [False, True])
def test_write_reach_persists_the_routing_date(
    tmp_path: Path, country: str, uses_destination_counter: bool
) -> None:
    from aequitas.analytics.reach import ReachConfig, write_reach

    folder = tmp_path / country
    folder.mkdir()
    origin_path = {
        "england": tmp_path / "master_lsoa_table.parquet",
        "ireland": folder / "sa_table.parquet",
        "netherlands": folder / "buurt_table.parquet",
    }[country]
    pd.DataFrame({"lsoa": ["a"], "lat": [52.0], "lon": [0.0]}).to_parquet(origin_path)
    pd.DataFrame({"dest_id": ["j1"], "lat": [52.0], "lon": [0.0]}).to_parquet(
        folder / "destinations_jobs.parquet"
    )
    matrix = pd.DataFrame({"origin_id": ["a"], "dest_id": ["j1"], "minutes": [10]})

    class CounterEngine(StaticMinuteEngine):
        def destination_counts(
            self, origins: pd.DataFrame, destinations: pd.DataFrame, departure: datetime
        ) -> pd.DataFrame:
            return pd.DataFrame({"lsoa": ["a"], "t_15": [1], "t_30": [1], "t_45": [1]})

    engine = CounterEngine(matrix) if uses_destination_counter else StaticMinuteEngine(matrix)
    path = write_reach(
        ReachConfig(tmp_path, tmp_path / "raw", country=country, dest_types=("jobs",)),
        engine=engine,
        departure=datetime(2026, 4, 7, 8, tzinfo=UTC),
    )
    assert path is not None
    assert pd.read_parquet(path)[["reference_date", "t_45"]].values.tolist() == [["2026-04-07", 1]]


def test_itl1_code_filters_region_name(tmp_path):
    """E12000005 is the West Midlands name in the warehouse, not a region_code column."""
    from aequitas.analytics.reach import ReachConfig, StaticMinuteEngine, write_reach

    origins = pd.DataFrame(
        {
            "lsoa": ["E01000001", "E01000002"],
            "lat": [52.48, 51.50],
            "lon": [-1.89, -0.12],
            "region": ["West Midlands", "London"],
        }
    )
    origins.to_parquet(tmp_path / "master_lsoa_table.parquet", index=False)
    (tmp_path / "england").mkdir()
    pd.DataFrame(
        {"dest_id": ["j1"], "dest_type": ["jobs"], "lat": [52.49], "lon": [-1.90]}
    ).to_parquet(tmp_path / "england" / "destinations_jobs.parquet", index=False)
    matrix = pd.DataFrame(
        {
            "origin_id": ["E01000001", "E01000002"],
            "dest_id": ["j1", "j1"],
            "minutes": [10, 12],
        }
    )
    out = write_reach(
        ReachConfig(
            processed_dir=tmp_path,
            raw_dir=tmp_path / "raw",
            region="E12000005",
            country="england",
            dest_types=("jobs",),
            force=True,
        ),
        engine=StaticMinuteEngine(matrix),
        departure=datetime(2024, 6, 11, 8, tzinfo=UTC),
    )
    assert out is not None
    written = pd.read_parquet(out)
    assert set(written["lsoa"]) == {"E01000001"}


def test_checkpoint_records_parquet_sha256(tmp_path: Path) -> None:
    path = tmp_path / "lsoa_access_times.parquet"
    rows = pd.DataFrame({"lsoa": ["a"], "dest_type": ["jobs"], "t_45": [2]})
    checkpoint_reach(path, rows, region=None)
    manifest = json.loads((tmp_path / "lsoa_access_times.meta.json").read_text(encoding="utf-8"))
    assert manifest["parquet_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("absent", "manifest is missing"),
        ("unreadable", "manifest could not be read"),
        ("truncated", "manifest could not be read"),
        ("missing_sha", "manifest is missing the Parquet SHA-256"),
        ("rows", "row count"),
        ("mtime", "older than"),
        ("inode", "replaced or modified"),
    ],
)
def test_read_reach_checkpoint_reports_manifest_integrity_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, reason: str
) -> None:
    path = tmp_path / "lsoa_access_times.parquet"
    sidecar = tmp_path / META_NAME
    rows = pd.DataFrame(
        {"lsoa": ["a"], "dest_type": ["jobs"], "t_45": [2], "reference_date": ["2026-04-07"]}
    )
    checkpoint_reach(path, rows, region=None)
    manifest = json.loads(sidecar.read_text(encoding="utf-8"))
    manifest["reference_date"] = "2026-04-07"
    if fault == "missing_sha":
        del manifest["parquet_sha256"]
    if fault == "rows":
        manifest["rows"] = 2
    sidecar.write_text(json.dumps(manifest), encoding="utf-8")
    if fault == "absent":
        sidecar.unlink()
    elif fault == "unreadable":
        sidecar.unlink()
        sidecar.mkdir()
    elif fault == "truncated":
        sidecar.write_text('{"reference_date":', encoding="utf-8")
    elif fault == "mtime":
        os.utime(sidecar, (1, 1))
    elif fault == "inode":
        replacement = tmp_path / "replacement.parquet"
        replacement.write_bytes(path.read_bytes())
        mtime = path.stat().st_mtime_ns
        os.utime(replacement, ns=(mtime, mtime))
        read_parquet = pd.read_parquet

        def replace_after_read(parquet: object) -> pd.DataFrame:
            frame = read_parquet(parquet)
            os.replace(replacement, path)
            return frame

        monkeypatch.setattr(pd, "read_parquet", replace_after_read)

    checkpoint = read_reach_checkpoint(path)
    assert checkpoint.reference_date is None
    assert isinstance(checkpoint.integrity_error, ReachIntegrityReason)
    assert reason in checkpoint.integrity_error


def test_checkpoint_refuses_to_merge_mismatched_parquet(tmp_path: Path) -> None:
    path = tmp_path / "lsoa_access_times.parquet"
    sidecar = tmp_path / META_NAME
    rows = pd.DataFrame({"lsoa": ["a"], "dest_type": ["jobs"], "t_45": [2]})
    checkpoint_reach(path, rows, region=None)
    rows.assign(t_45=20).to_parquet(path)
    before = path.read_bytes(), sidecar.read_bytes()

    with pytest.raises(RuntimeError, match="Cannot resume.*SHA-256"):
        checkpoint_reach(path, rows.assign(lsoa="b"), region=None)

    assert (path.read_bytes(), sidecar.read_bytes()) == before


def test_write_reach_refuses_to_skip_unverified_cached_origins(tmp_path: Path) -> None:
    from aequitas.analytics.reach import ReachConfig, reach_output_path, write_reach

    pd.DataFrame({"lsoa": ["a"]}).to_parquet(tmp_path / "master_lsoa_table.parquet")
    country_dir = tmp_path / "england"
    country_dir.mkdir()
    pd.DataFrame({"dest_id": ["j1"]}).to_parquet(country_dir / "destinations_jobs.parquet")
    path = reach_output_path(tmp_path)
    rows = pd.DataFrame({"lsoa": ["a"], "dest_type": ["jobs"], "t_45": [2]})
    checkpoint_reach(path, rows, region=None)
    rows.assign(t_45=20).to_parquet(path)

    cfg = ReachConfig(tmp_path, tmp_path / "raw", dest_types=("jobs",))
    matrix = pd.DataFrame({"origin_id": ["a"], "dest_id": ["j1"], "minutes": [10]})
    with pytest.raises(RuntimeError, match="Cannot resume.*SHA-256"):
        write_reach(
            cfg, engine=StaticMinuteEngine(matrix), departure=datetime(2026, 4, 7, tzinfo=UTC)
        )


def test_checkpoint_publishes_manifest_by_atomic_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "lsoa_access_times.parquet"
    sidecar = tmp_path / META_NAME
    rows = pd.DataFrame({"lsoa": ["a"], "dest_type": ["jobs"], "t_45": [2]})
    checkpoint_reach(path, rows, region=None)
    old_sidecar = sidecar.read_bytes()
    replace = os.replace

    def interrupt_manifest_replace(source: Path, destination: Path) -> None:
        if Path(destination) == sidecar:
            assert Path(source) != sidecar
            assert json.loads(Path(source).read_bytes())["rows"] == 2
            assert sidecar.read_bytes() == old_sidecar
            raise OSError("interrupted manifest publication")
        replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt_manifest_replace)
        with pytest.raises(OSError, match="interrupted manifest publication"):
            checkpoint_reach(path, rows.assign(lsoa="b"), region=None)

    assert sidecar.read_bytes() == old_sidecar
    assert set(tmp_path.iterdir()) == {path, sidecar}
    assert read_reach_checkpoint(path).integrity_error is not None


def test_checkpoint_keeps_proven_routing_date_for_retained_legacy_rows(tmp_path: Path) -> None:
    path = tmp_path / "lsoa_access_times.parquet"
    rows = pd.DataFrame({"lsoa": ["a"], "dest_type": ["jobs"], "t_45": [2]})
    rows.to_parquet(path)
    (tmp_path / "lsoa_access_times.meta.json").write_text(
        json.dumps({
            "reference_date": "2026-04-07",
            "rows": 1,
            "parquet_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }),
        encoding="utf-8",
    )
    checkpoint_reach(
        path, rows.assign(lsoa="b", t_45=3, reference_date="2026-04-07"), region=None
    )
    assert pd.read_parquet(path)[["lsoa", "reference_date", "t_45"]].values.tolist() == [
        ["a", "2026-04-07", 2], ["b", "2026-04-07", 3],
    ]


def test_missing_input_writes_no_parquet(tmp_path):
    """PBF, GTFS, or destinations absent: no parquet, no invented counts."""
    from aequitas.analytics.reach import ReachConfig, write_reach

    origins = pd.DataFrame({"lsoa": ["E01000001"], "region_code": ["E12000005"]})
    origins.to_parquet(tmp_path / "master_lsoa_table.parquet", index=False)
    raw = tmp_path / "raw"
    raw.mkdir()
    out = write_reach(
        ReachConfig(processed_dir=tmp_path, raw_dir=raw, region="E12000005", country="england"),
        engine=None,
    )
    assert out is None
    assert not (tmp_path / "reach" / "lsoa_access_times.parquet").exists()


def test_missing_r5py_writes_no_parquet(tmp_path, monkeypatch):
    """Street and timetable files exist, r5py does not: still write nothing."""
    from aequitas.analytics import reach as reach_mod
    from aequitas.analytics.reach import ReachConfig, write_reach

    origins = pd.DataFrame(
        {"lsoa": ["E01000001"], "lat": [52.48], "lon": [-1.89], "region_code": ["E12000005"]}
    )
    origins.to_parquet(tmp_path / "master_lsoa_table.parquet", index=False)
    jobs = pd.DataFrame(
        {"dest_id": ["j1"], "dest_type": ["jobs"], "lat": [52.49], "lon": [-1.90]}
    )
    (tmp_path / "england").mkdir()
    jobs.to_parquet(tmp_path / "england" / "destinations_jobs.parquet", index=False)
    raw = tmp_path / "raw"
    (raw / "osm").mkdir(parents=True)
    (raw / "osm" / "england-latest.osm.pbf").write_bytes(b"not-a-pbf")
    (raw / "bods").mkdir(parents=True)
    (raw / "bods" / "bods_gtfs_all.zip").write_bytes(b"not-a-zip")

    def _no_r5(_pbf, _gtfs):
        raise RuntimeError("r5py is not installed")

    monkeypatch.setattr(reach_mod, "try_build_r5_engine", _no_r5)
    out = write_reach(
        ReachConfig(
            processed_dir=tmp_path,
            raw_dir=raw,
            region="E12000005",
            country="england",
            force=True,
        ),
        engine=None,
    )
    assert out is None
    assert not (tmp_path / "reach" / "lsoa_access_times.parquet").exists()


@pytest.mark.parametrize("country", ["ireland", "netherlands", "france"])
def test_api_reach_never_returns_england_lsoa_count(country: str):
    from fastapi.testclient import TestClient

    from aequitas.api.app import create_app

    client = TestClient(create_app())
    resp = client.get("/api/reach", params={"country": country, "dest_type": "jobs", "cutoff": 45})
    assert resp.status_code == 200
    body = resp.json()
    # England's LSOA count must never leak into another country's answer.
    assert body["n_areas"] != 33755
    if body["available"]:
        assert body["n_areas"] > 0
    else:
        assert body["n_areas"] is None
        assert country in str(body.get("note") or "").lower()


@pytest.mark.requires_data
def test_full_england_reach_optional():
    from aequitas.analytics.reach import reach_output_path
    from aequitas.core.config import PipelineConfig

    path = reach_output_path(PipelineConfig().processed_dir)
    if not path.exists():
        pytest.skip("no precomputed reach pack")
    df = pd.read_parquet(path)
    assert "t_45" in df.columns
