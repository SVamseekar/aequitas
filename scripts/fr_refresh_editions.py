"""FR-06d: replace NAP zips with no service on the reference weekday by the NAP edition that has it.

For each ``nap_gtfs/<id>.zip`` with no public transport trip on the reference day, try the
NAP's current resource URLs, then every archived edition in its resource history (newest
first). The first valid GTFS zip with service that day replaces the local copy; the old copy
is kept as ``<id>.zip.pre-fr06d``. Provenance goes into ``nap_gtfs_manifest.json`` (the file the
pipeline reads) and every check, hit or miss, into ``nap_fr06d_refresh_log.json``.

Run: ``uv run python scripts/fr_refresh_editions.py --raw-dir data/raw [--day 2026-12-08]``.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

from loguru import logger

from aequitas.france.constants import ALL_PT_ROUTE_TYPES
from aequitas.france.nap_harvest import (
    MANIFEST_NAME,
    _stream,
    candidate_urls,
    fetch_catalog,
    fetch_history,
    new_session,
    sha256_file,
    validate_gtfs_zip,
)

REFERENCE_DAY = date(2026, 12, 8)
BACKUP_SUFFIX = ".pre-fr06d"
LOG_NAME = "nap_fr06d_refresh_log.json"
TASK = "FR-06d"
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

type Download = Callable[[str, Path], str]
type HistoryOf = Callable[[dict], list[dict]]


def _table(zf: zipfile.ZipFile, name: str) -> list[dict[str, str]] | None:
    member = next((n for n in zf.namelist() if Path(n).name.lower() == name), None)
    if member is None:
        return None
    text = zf.read(member).decode("utf-8-sig", errors="replace")
    return [
        {(k or "").strip(): (v or "").strip() for k, v in row.items()}
        for row in csv.DictReader(io.StringIO(text))
    ]


def _day(value: str) -> date | None:
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError:
        return None


def service_on(path: Path, day: date) -> bool:
    """True when at least one trip on a public transport route runs on ``day``."""
    with zipfile.ZipFile(path) as zf:
        routes = _table(zf, "routes.txt") or []
        transit = {
            r["route_id"]
            for r in routes
            if r.get("route_type", "").lstrip("-").isdigit()
            and int(r["route_type"]) in ALL_PT_ROUTE_TYPES
        }
        services = {
            t["service_id"] for t in _table(zf, "trips.txt") or [] if t.get("route_id") in transit
        }
        active: set[str] = set()
        flag = _WEEKDAYS[day.weekday()]
        for row in _table(zf, "calendar.txt") or []:
            start, end = _day(row.get("start_date", "")), _day(row.get("end_date", ""))
            if start and end and start <= day <= end and row.get(flag) == "1":
                active.add(row["service_id"])
        stamp = day.strftime("%Y%m%d")
        for row in _table(zf, "calendar_dates.txt") or []:
            if row.get("date") != stamp:
                continue
            if row.get("exception_type") == "1":
                active.add(row["service_id"])
            elif row.get("exception_type") == "2":
                active.discard(row["service_id"])
    return bool(active & services)


def edition_dates(path: Path) -> tuple[str | None, str | None]:
    """First and last service date the zip's calendars cover."""
    days: list[date] = []
    with zipfile.ZipFile(path) as zf:
        for row in _table(zf, "calendar.txt") or []:
            days += [
                d for d in (_day(row.get("start_date", "")), _day(row.get("end_date", ""))) if d
            ]
        for row in _table(zf, "calendar_dates.txt") or []:
            if row.get("exception_type") == "1" and (d := _day(row.get("date", ""))):
                days.append(d)
    if not days:
        return None, None
    return min(days).isoformat(), max(days).isoformat()


def stale_feeds(gtfs_dir: Path, day: date) -> list[str]:
    """Resource ids of valid local zips with no transit service on ``day``."""
    out = []
    for path in sorted(gtfs_dir.glob("*.zip")):
        if not validate_gtfs_zip(path, deep=False)[0]:
            continue
        try:
            if not service_on(path, day):
                out.append(path.stem)
        except (zipfile.BadZipFile, OSError, KeyError) as exc:
            logger.warning("{}: unreadable ({})", path.name, type(exc).__name__)
    return out


def _candidates(row: dict, history: list[dict]) -> list[dict]:
    cands = candidate_urls(row)
    seen = {c["url"] for c in cands}
    for snap in history:
        if snap["url"] not in seen:
            seen.add(snap["url"])
            cands.append(
                {"kind": "nap-archive", "url": snap["url"], "snapshot": snap.get("snapshot")}
            )
    return cands


def _refresh_one(
    rid: str,
    gtfs_dir: Path,
    day: date,
    row: dict,
    history: list[dict],
    download: Download,
    work_dir: Path,
) -> dict:
    dest = gtfs_dir / f"{rid}.zip"
    entry: dict = {
        "resource_id": rid,
        "old_sha256": sha256_file(dest),
        "old_edition": list(edition_dates(dest)),
        "attempts": [],
    }
    for n, cand in enumerate(_candidates(row, history)):
        part = work_dir / f"{rid}.{n}.zip"
        outcome = download(cand["url"], part)
        attempt = {
            "kind": cand["kind"],
            "url": cand["url"],
            "snapshot": cand.get("snapshot"),
            "outcome": outcome,
        }
        entry["attempts"].append(attempt)
        if outcome != "ok":
            part.unlink(missing_ok=True)
            continue
        ok, why = validate_gtfs_zip(part)
        if not ok:
            attempt["outcome"] = f"invalid-zip:{why}"
            part.unlink(missing_ok=True)
            continue
        attempt["edition"] = list(edition_dates(part))
        if not service_on(part, day):
            attempt["outcome"] = "no-service-on-day"
            part.unlink(missing_ok=True)
            continue
        backup = dest.with_name(dest.name + BACKUP_SUFFIX)
        if backup.exists():
            raise FileExistsError(f"{backup} already exists; refusing to overwrite a backup")
        os.replace(dest, backup)
        os.replace(part, dest)
        attempt["outcome"] = "used"
        entry.update(
            outcome="refreshed",
            source_url=cand["url"],
            source_kind=cand["kind"],
            snapshot=cand.get("snapshot"),
            new_edition=attempt["edition"],
            sha256=sha256_file(dest),
            bytes=dest.stat().st_size,
        )
        return entry
    entry["outcome"] = "no_edition_with_service"
    return entry


def _update_manifest(
    raw: Path, entries: list[dict], catalog: dict[int, dict], day: date, fetched_at: str
) -> None:
    path = raw / MANIFEST_NAME
    manifest = json.loads(path.read_text(encoding="utf-8"))
    by_id = {e["resource_id"]: e for e in entries if e["outcome"] == "refreshed"}
    for feed in manifest["feeds"]:
        e = by_id.get(str(feed.get("resource_id")))
        if e is None:
            continue
        cat = catalog.get(int(e["resource_id"]), {})
        feed.update(
            status="refreshed",
            source_url=e["source_url"],
            source_kind=e["source_kind"],
            vintage=e["snapshot"] or cat.get("updated") or feed.get("vintage"),
            sha256=e["sha256"],
            bytes=e["bytes"],
            fetched_at=fetched_at,
            edition_start=e["new_edition"][0],
            edition_end=e["new_edition"][1],
            previous_sha256=feed.get("sha256"),
            previous_edition_end=e["old_edition"][1],
            previous_backup=f"{e['resource_id']}.zip{BACKUP_SUFFIX}",
            refresh_task=TASK,
            refresh_reason=f"no service on reference weekday {day.isoformat()}",
        )
        if cat.get("updated"):
            feed["nap_updated"] = cat["updated"]
        feed.pop("stale", None)
        feed.pop("file_downloaded", None)
    summary = manifest.setdefault("summary", {})
    for status in ("present", "recovered", "refreshed"):
        if status in summary:
            summary[status] = sum(f.get("status") == status for f in manifest["feeds"])
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(manifest, indent=1, ensure_ascii=False, default=str), encoding="utf-8"
    )
    os.replace(tmp, path)


def refresh(
    raw: Path,
    day: date,
    *,
    catalog: dict[int, dict],
    history_of: HistoryOf,
    download: Download,
    work_dir: Path,
    fetched_at: str,
) -> dict:
    """Check every no-service zip against the NAP; replace it where an edition has service."""
    gtfs_dir = raw / "nap_gtfs"
    work_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    for rid in stale_feeds(gtfs_dir, day):
        row = catalog.get(int(rid)) if rid.isdigit() else None
        if row is None:
            entries.append(
                {
                    "resource_id": rid,
                    "outcome": "not_in_nap_catalogue",
                    "old_edition": list(edition_dates(gtfs_dir / f"{rid}.zip")),
                }
            )
            continue
        entry = _refresh_one(rid, gtfs_dir, day, row, history_of(row), download, work_dir)
        logger.info("{} {}", rid, entry["outcome"])
        entries.append(entry)
    _update_manifest(raw, entries, catalog, day, fetched_at)
    log = {
        "task": TASK,
        "reference_day": day.isoformat(),
        "fetched_at": fetched_at,
        "feeds": entries,
    }
    (raw / LOG_NAME).write_text(json.dumps(log, indent=1, ensure_ascii=False), encoding="utf-8")
    return log


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    ap.add_argument("--day", type=date.fromisoformat, default=REFERENCE_DAY)
    ap.add_argument("--work-dir", type=Path, default=Path("data/scratch/fr06d/downloads"))
    args = ap.parse_args()
    session = new_session()
    catalog = {r["resource_id"]: r for r in fetch_catalog(session)}

    def history_of(row: dict) -> list[dict]:
        return fetch_history(
            session, str(row.get("dataset_id") or row.get("dataset_slug")), row["resource_id"]
        )

    log = refresh(
        args.raw_dir / "france",
        args.day,
        catalog=catalog,
        history_of=history_of,
        download=lambda url, part: _stream(session, url, part)[0],
        work_dir=args.work_dir,
        fetched_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    for e in log["feeds"]:
        print(e["resource_id"], e["outcome"], e.get("old_edition"), e.get("new_edition"))


if __name__ == "__main__":
    main()
