"""FR-06d: refresh NAP feeds with no service on the reference weekday."""

import json
import zipfile
from datetime import date
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType

import pytest

DAY = date(2026, 12, 8)  # a Tuesday


def load_script() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "scripts" / "fr_refresh_editions.py"
    spec = spec_from_file_location("fr_refresh_editions", path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mod = load_script()


def make_zip(
    path: Path,
    *,
    calendar: list[str] | None = None,
    dates: list[str] | None = None,
    route_type: int = 3,
) -> Path:
    files = {
        "stops.txt": "stop_id,stop_lat,stop_lon\nS1,48.0,2.0\n",
        "routes.txt": f"route_id,route_type\nR1,{route_type}\n",
        "trips.txt": "route_id,service_id,trip_id\nR1,SV,T1\n",
        "stop_times.txt": "trip_id,stop_id,stop_sequence,departure_time\nT1,S1,1,08:00:00\n",
    }
    if calendar is not None:
        head = (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
            "start_date,end_date"
        )
        files["calendar.txt"] = "\n".join([head, *calendar]) + "\n"
    if dates is not None:
        files["calendar_dates.txt"] = "\n".join(["service_id,date,exception_type", *dates]) + "\n"
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return path


def test_weekday_in_range_has_service(tmp_path: Path) -> None:
    z = make_zip(tmp_path / "a.zip", calendar=["SV,1,1,1,1,1,0,0,20261001,20270331"])
    assert mod.service_on(z, DAY) is True
    assert mod.edition_dates(z) == ("2026-10-01", "2027-03-31")


def test_calendar_ended_before_day(tmp_path: Path) -> None:
    z = make_zip(tmp_path / "a.zip", calendar=["SV,1,1,1,1,1,0,0,20260901,20261203"])
    assert mod.service_on(z, DAY) is False


def test_tuesday_flag_off(tmp_path: Path) -> None:
    z = make_zip(tmp_path / "a.zip", calendar=["SV,1,0,1,1,1,0,0,20261001,20270331"])
    assert mod.service_on(z, DAY) is False


def test_calendar_dates_add_and_remove(tmp_path: Path) -> None:
    added = make_zip(tmp_path / "a.zip", dates=["SV,20261208,1"])
    assert mod.service_on(added, DAY) is True
    removed = make_zip(
        tmp_path / "b.zip", calendar=["SV,1,1,1,1,1,0,0,20261001,20270331"], dates=["SV,20261208,2"]
    )
    assert mod.service_on(removed, DAY) is False


def test_non_transit_route_type_does_not_count(tmp_path: Path) -> None:
    z = make_zip(tmp_path / "a.zip", calendar=["SV,1,1,1,1,1,1,1,20261001,20270331"], route_type=99)
    assert mod.service_on(z, DAY) is False


def test_no_calendar_tables_has_no_service(tmp_path: Path) -> None:
    assert mod.service_on(make_zip(tmp_path / "a.zip"), DAY) is False


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    raw = tmp_path / "raw" / "france"
    gtfs = raw / "nap_gtfs"
    gtfs.mkdir(parents=True)
    make_zip(gtfs / "1.zip", calendar=["SV,1,1,1,1,1,0,0,20260901,20261203"])  # stale
    make_zip(gtfs / "2.zip", calendar=["SV,1,1,1,1,1,0,0,20260901,20270630"])  # live
    manifest = {
        "summary": {},
        "feeds": [
            {"resource_id": 1, "status": "present", "sha256": "old", "path": str(gtfs / "1.zip")},
            {"resource_id": 2, "status": "present", "sha256": "keep", "path": str(gtfs / "2.zip")},
        ],
    }
    (raw / "nap_gtfs_manifest.json").write_text(json.dumps(manifest))
    return raw, gtfs


def test_stale_targets_only(tmp_path: Path) -> None:
    _, gtfs = _setup(tmp_path)
    assert mod.stale_feeds(gtfs, DAY) == ["1"]


def test_refresh_picks_first_edition_with_service(tmp_path: Path) -> None:
    raw, gtfs = _setup(tmp_path)
    catalog = {
        1: {
            "resource_id": 1,
            "url": "https://x/current",
            "updated": "2026-12-09T00:00:00Z",
            "is_available": True,
            "conversions": [],
        }
    }
    history = [{"url": "https://x/h1", "snapshot": "2026-12-09T18:00:00Z"}]

    def download(url: str, part: Path) -> str:
        if url == "https://x/current":  # still the stale edition
            make_zip(part, calendar=["SV,1,1,1,1,1,0,0,20260901,20261203"])
        elif url == "https://x/h1":
            make_zip(part, calendar=["SV,1,1,1,1,1,0,0,20261005,20270331"])
        else:
            return "http-404"
        return "ok"

    log = mod.refresh(
        raw,
        DAY,
        catalog=catalog,
        history_of=lambda row: history,
        download=download,
        work_dir=tmp_path / "work",
        fetched_at="2026-12-10T10:00:00Z",
    )
    row = log["feeds"][0]
    assert row["resource_id"] == "1" and row["outcome"] == "refreshed"
    assert row["old_edition"] == ["2026-09-01", "2026-12-03"]
    assert row["new_edition"] == ["2026-10-05", "2027-03-31"]
    assert row["source_url"] == "https://x/h1"
    assert (gtfs / "1.zip.pre-fr06d").exists()
    assert mod.service_on(gtfs / "1.zip", DAY)
    manifest = json.loads((raw / "nap_gtfs_manifest.json").read_text())
    feed = next(f for f in manifest["feeds"] if f["resource_id"] == 1)
    assert feed["status"] == "refreshed" and feed["source_url"] == "https://x/h1"
    assert feed["sha256"] == mod.sha256_file(gtfs / "1.zip")
    assert feed["edition_start"] == "2026-10-05" and feed["fetched_at"] == "2026-12-10T10:00:00Z"
    assert feed["previous_sha256"] == "old"
    untouched = next(f for f in manifest["feeds"] if f["resource_id"] == 2)
    assert untouched["sha256"] == "keep"


def test_no_edition_with_service_keeps_zip(tmp_path: Path) -> None:
    raw, gtfs = _setup(tmp_path)
    before = (gtfs / "1.zip").read_bytes()
    catalog = {1: {"resource_id": 1, "url": "https://x/current", "conversions": []}}

    def download(url: str, part: Path) -> str:
        make_zip(part, calendar=["SV,1,1,1,1,1,0,0,20260901,20261203"])
        return "ok"

    log = mod.refresh(
        raw,
        DAY,
        catalog=catalog,
        history_of=lambda row: [],
        download=download,
        work_dir=tmp_path / "work",
        fetched_at="t",
    )
    assert log["feeds"][0]["outcome"] == "no_edition_with_service"
    assert (gtfs / "1.zip").read_bytes() == before
    assert not (gtfs / "1.zip.pre-fr06d").exists()


def test_absent_from_catalogue_is_logged(tmp_path: Path) -> None:
    raw, _ = _setup(tmp_path)
    log = mod.refresh(
        raw,
        DAY,
        catalog={},
        history_of=lambda row: [],
        download=lambda url, part: pytest.fail("no download"),
        work_dir=tmp_path / "work",
        fetched_at="t",
    )
    assert log["feeds"][0]["outcome"] == "not_in_nap_catalogue"
