"""NAP GTFS full harvest: recover the feeds the first pass missed, record provenance.

The first pass (``download.download_nap_gtfs``) fetched ``resource.url`` only,
with a bare User-Agent and no retry. Regional hosts answered 403 (WAF) or timed
out. This module retries every missing catalog feed through each URL the
transport.data.gouv.fr API exposes for that resource, in order:

1. ``url``            the data.gouv.fr stable redirect (the publisher's live file)
2. ``nap-proxy``      ``transport.data.gouv.fr/resources/<id>/download`` (NAP re-serves the file)
3. ``original_url``   the publisher URL itself
4. ``conversion``     NAP GTFS conversions of the resource, when listed
5. ``nap-archive``    ``history[].permanent_url``: the dated copy NAP itself downloaded
                      and stores (newest first). Same file, older vintage; the
                      snapshot timestamp is recorded in the manifest.

Nothing is invented: a feed no URL can deliver stays ``missing`` with the
reason per URL. Every feed on disk (existing or recovered) gets a manifest row
with source URL, licence, vintage and sha256 of the zip.

Run: ``uv run python -m aequitas.france.nap_harvest --raw-dir data/raw``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import threading
import zipfile
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter, sleep

import requests
from loguru import logger

from aequitas.france.constants import NAP_DATASETS_URL

NAP_API = NAP_DATASETS_URL.rsplit("/", 1)[0]
NAP_RESOURCE_DOWNLOAD = "https://transport.data.gouv.fr/resources/{resource_id}/download"
MANIFEST_NAME = "nap_gtfs_manifest.json"
SUPERSEDED_DIR = "_superseded"
USABLE = ("present", "recovered", "refreshed")
REQUIRED_MEMBERS = ("stops.txt", "routes.txt", "trips.txt", "stop_times.txt")
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "application/zip,application/octet-stream;q=0.9,*/*;q=0.5",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.6",
}
CONNECT_TIMEOUT_S = 12
READ_TIMEOUT_S = 180
MAX_RETRIES = 3
ARCHIVE_SNAPSHOTS = 3
_MIN_ZIP_BYTES = 200
_RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(_HEADERS)
    return s


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def validate_gtfs_zip(path: Path, *, deep: bool = True) -> tuple[bool, str]:
    """True only for a readable zip holding the four GTFS tables the pipeline needs."""
    if not path.exists() or path.stat().st_size < _MIN_ZIP_BYTES:
        return False, "too-small"
    if not zipfile.is_zipfile(path):
        return False, "not-a-zip"
    try:
        with zipfile.ZipFile(path) as zf:
            names = {Path(n).name.lower() for n in zf.namelist()}
            missing = [m for m in REQUIRED_MEMBERS if m not in names]
            if missing:
                return False, "missing-" + "+".join(m.removesuffix(".txt") for m in missing)
            bad = zf.testzip() if deep else None
            if bad is not None:
                return False, f"corrupt-member:{bad}"
    except (zipfile.BadZipFile, OSError, NotImplementedError, RuntimeError) as exc:
        return False, f"unreadable:{type(exc).__name__}"
    return True, "ok"


# --------------------------------------------------------------------------- catalog


def fetch_catalog(session: requests.Session) -> list[dict]:
    """GTFS resources of every NAP dataset, with licence and publisher context."""
    resp = session.get(f"{NAP_API}/datasets", timeout=(CONNECT_TIMEOUT_S, 240))
    resp.raise_for_status()
    rows: list[dict] = []
    for ds in resp.json():
        pub = ds.get("publisher") or {}
        for res in ds.get("resources") or []:
            if (res.get("format") or "").lower() != "gtfs":
                continue
            rows.append(
                {
                    "resource_id": int(res["id"]),
                    "dataset_id": ds.get("datagouv_id"),
                    "dataset_slug": ds.get("slug"),
                    "title": ds.get("title"),
                    "resource_title": res.get("title"),
                    "publisher": pub.get("name") if isinstance(pub, dict) else str(pub),
                    "licence": ds.get("licence"),
                    "url": res.get("url"),
                    "original_url": res.get("original_url"),
                    "page_url": res.get("page_url"),
                    "updated": res.get("updated"),
                    "is_available": res.get("is_available"),
                    "conversions": [
                        c for c in (res.get("conversions") or [])
                        if isinstance(c, dict) and str(c.get("format", "")).lower() == "gtfs"
                    ],
                }
            )
    logger.info("NAP API: {} GTFS resources", len(rows))
    return rows


def fetch_history(session: requests.Session, dataset_ref: str, resource_id: int) -> list[dict]:
    """Archived copies NAP holds for one resource, newest first."""
    resp = session.get(f"{NAP_API}/datasets/{dataset_ref}", timeout=(CONNECT_TIMEOUT_S, 120))
    resp.raise_for_status()
    out = []
    for h in resp.json().get("history") or []:
        pl = h.get("payload") or {}
        if int(h.get("resource_id") or -1) != int(resource_id) or not pl.get("permanent_url"):
            continue
        out.append(
            {
                "url": pl["permanent_url"],
                "snapshot": pl.get("download_datetime"),
                "bytes": pl.get("filesize"),
                "publisher_url": pl.get("resource_url"),
            }
        )
    return sorted(out, key=lambda r: r["snapshot"] or "", reverse=True)


def candidate_urls(row: dict, history: Iterable[dict] = ()) -> list[dict]:
    """Ordered, de-duplicated download candidates for one resource."""
    cands: list[dict] = []

    def add(kind: str, url: str | None, **extra: object) -> None:
        if url and all(url != c["url"] for c in cands):
            cands.append({"kind": kind, "url": url, **extra})

    add("api-url", row.get("url"))
    add("nap-proxy", NAP_RESOURCE_DOWNLOAD.format(resource_id=row["resource_id"]))
    add("original-url", row.get("original_url"))
    for conv in row.get("conversions") or []:
        add("conversion", conv.get("url") or conv.get("permanent_url"))
    for snap in list(history)[:ARCHIVE_SNAPSHOTS]:
        add("nap-archive", snap["url"], snapshot=snap.get("snapshot"))
    return cands


# --------------------------------------------------------------------------- download


def _stream(session: requests.Session, url: str, part: Path) -> tuple[str, int]:
    """Download ``url`` to ``part``. Returns (outcome, http_status). Retries transient failures."""
    last = "error"
    status = 0
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with session.get(url, stream=True, timeout=(CONNECT_TIMEOUT_S, READ_TIMEOUT_S),
                             allow_redirects=True) as resp:
                status = resp.status_code
                if status == 200:
                    with part.open("wb") as fh:
                        for block in resp.iter_content(1 << 20):
                            fh.write(block)
                    return "ok", status
                last = f"http-{status}"
                if status not in _RETRY_STATUS:
                    return last, status
        except requests.exceptions.ConnectTimeout:
            last = "connect-timeout"
        except requests.exceptions.ReadTimeout:
            last = "read-timeout"
        except requests.exceptions.SSLError:
            return "ssl-error", status
        except requests.exceptions.ConnectionError as exc:
            last = "connection-error:" + type(exc.args[0] if exc.args else exc).__name__
        except requests.exceptions.RequestException as exc:
            return f"request-error:{type(exc).__name__}", status
        sleep(min(2.0 * attempt, 8.0))
    return last, status


def _archive_old(dest: Path, superseded: Path) -> None:
    """Move an existing copy aside (never deleted) before a fresher one takes its place."""
    superseded.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(dest.stat().st_mtime, UTC).strftime("%Y%m%d")
    target = superseded / f"{dest.stem}.{stamp}.zip"
    n = 1
    while target.exists():
        target = superseded / f"{dest.stem}.{stamp}.{n}.zip"
        n += 1
    os.replace(dest, target)


def recover_one(
    row: dict, dest_dir: Path, *, session: requests.Session | None = None,
    history: Iterable[dict] = (), superseded_dir: Path | None = None,
) -> dict:
    """Try each candidate URL until one yields a valid GTFS zip at ``dest_dir/<id>.zip``.

    With ``superseded_dir`` an existing copy is moved there once the new one validates.
    """
    sess = session or new_session()
    dest = dest_dir / f"{row['resource_id']}.zip"
    part = dest.with_suffix(".zip.part")
    attempts: list[dict] = []
    for cand in candidate_urls(row, history):
        t0 = perf_counter()
        outcome, status = _stream(sess, cand["url"], part)
        if outcome == "ok":
            ok, why = validate_gtfs_zip(part)
            if ok:
                if superseded_dir is not None and dest.exists():
                    _archive_old(dest, superseded_dir)
                os.replace(part, dest)
                attempts.append({**cand, "outcome": "ok", "http": status,
                                 "seconds": round(perf_counter() - t0, 1)})
                return {"recovered": True, "attempts": attempts, "used": cand,
                        "sha256": sha256_file(dest), "bytes": dest.stat().st_size}
            outcome = f"invalid-zip:{why}"
        part.unlink(missing_ok=True)
        attempts.append({**cand, "outcome": outcome, "http": status,
                         "seconds": round(perf_counter() - t0, 1)})
    return {"recovered": False, "attempts": attempts}


# --------------------------------------------------------------------------- manifest


def _load_prior_urls(raw_france: Path) -> dict[str, dict]:
    """First-pass log rows by resource id: tells where already-present zips came from."""
    log = raw_france / "nap_harvest_log.json"
    if not log.exists():
        return {}
    try:
        rows = json.loads(log.read_text(encoding="utf-8")).get("rows", [])
    except (OSError, ValueError):
        return {}
    return {str(r.get("resource_id")): r for r in rows}


def classify_reason(attempts: list[dict], is_available: bool | None) -> str:
    """One short reason for a feed no URL could deliver."""
    if not attempts:
        return "no-url"
    outcomes = [a["outcome"] for a in attempts]
    if any(o.startswith("invalid-zip") for o in outcomes):
        bad = next(o for o in outcomes if o.startswith("invalid-zip"))
        return f"{bad} (publisher serves a non-GTFS payload)"
    codes = sorted({o for o in outcomes if o.startswith("http-")})
    other = sorted({o for o in outcomes if not o.startswith("http-")})
    parts = codes + other
    base = "all urls failed: " + ", ".join(parts)
    return base + ("; NAP flags resource unavailable" if is_available is False else "")


def harvest(
    raw_dir: Path, *, workers: int = 6, limit: int | None = None,
    session: requests.Session | None = None, refresh_stale: bool = False,
) -> dict:
    """Recover missing catalog feeds; write the provenance manifest. Never deletes feeds.

    ``refresh_stale`` also re-downloads feeds whose copy on disk is older than the NAP's
    ``updated`` stamp; the old copy moves to ``nap_gtfs/_superseded/``.
    """
    t0 = perf_counter()
    raw_france = Path(raw_dir) / "france"
    dest_dir = raw_france / "nap_gtfs"
    dest_dir.mkdir(parents=True, exist_ok=True)
    sess = session or new_session()
    make_session = (lambda: session) if session is not None else new_session
    catalog = fetch_catalog(sess)
    prior = _load_prior_urls(raw_france)
    have = {p.stem for p in dest_dir.glob("*.zip")}

    todo = []
    refresh_ids: set[int] = set()
    for row in catalog:
        rid = str(row["resource_id"])
        if rid in have and validate_gtfs_zip(dest_dir / f"{rid}.zip", deep=False)[0]:
            if refresh_stale and is_stale(dest_dir / f"{rid}.zip", row):
                refresh_ids.add(row["resource_id"])
                todo.append(row)
            continue
        todo.append(row)
    if limit is not None:
        todo = todo[:limit]
    logger.info("NAP harvest: {} catalog, {} on disk, {} to recover", len(catalog), len(have), len(todo))

    hist_cache: dict[str, list[dict]] = {}
    lock = threading.Lock()

    def _work(row: dict) -> tuple[int, dict]:
        ref = row.get("dataset_id") or row.get("dataset_slug")
        key = f"{ref}:{row['resource_id']}"
        history: list[dict] = []
        try:
            with lock:
                cached = hist_cache.get(key)
            if cached is None:
                cached = fetch_history(sess, str(ref), row["resource_id"])
                with lock:
                    hist_cache[key] = cached
            history = cached
        except requests.exceptions.RequestException as exc:
            logger.warning("NAP history {}: {}", ref, type(exc).__name__)
        res = recover_one(
            row, dest_dir, session=make_session(), history=history,
            superseded_dir=dest_dir / SUPERSEDED_DIR if row["resource_id"] in refresh_ids else None,
        )
        logger.info("NAP {} {}", "recovered" if res["recovered"] else "missing", row["resource_id"])
        return row["resource_id"], res

    results: dict[int, dict] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for rid, res in pool.map(_work, todo):
            results[rid] = res

    earlier = read_manifest(raw_dir)
    previous = {str(f["resource_id"]): f for f in (earlier or {}).get("feeds", [])}
    feeds = _build_manifest_rows(catalog, dest_dir, prior, results, refresh_ids, previous)
    summary = _summarise(feeds, catalog, t0)
    manifest = {
        "generated_at": _now(),
        "api": f"{NAP_API}/datasets",
        "user_agent": BROWSER_UA,
        "licence_note": "Per-dataset licence in each row; the NAP aggregates open licences (lov2, ODbL, others).",
        "summary": summary,
        "feeds": feeds,
    }
    out = raw_france / MANIFEST_NAME
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(tmp, out)
    logger.info("NAP manifest {}: {}", out, summary)
    return summary


def is_stale(path: Path, row: dict) -> bool:
    """The NAP publishes a newer version than the file we hold (more than a day newer)."""
    updated = row.get("updated")
    if not updated:
        return False
    try:
        newest = datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
    except ValueError:
        return False
    if newest.tzinfo is None:
        newest = newest.replace(tzinfo=UTC)
    return (newest - datetime.fromtimestamp(path.stat().st_mtime, UTC)).total_seconds() > 86_400


_CARRIED = ("status", "source_url", "source_kind", "vintage", "attempts", "sha256", "bytes")


def _carry_forward(previous: dict | None, path: Path) -> dict | None:
    """Provenance of an earlier run's recovered/refreshed copy, if the file on disk is that copy."""
    if not previous or previous.get("status") not in ("recovered", "refreshed"):
        return None
    if previous.get("bytes") != path.stat().st_size or previous.get("sha256") != sha256_file(path):
        return None
    return {k: previous[k] for k in _CARRIED if k in previous}


def _build_manifest_rows(
    catalog: list[dict], dest_dir: Path, prior: dict[str, dict], results: dict[int, dict],
    refresh_ids: set[int] = frozenset(), previous: dict[str, dict] | None = None,
) -> list[dict]:
    previous = previous or {}
    feeds: list[dict] = []
    seen: set[str] = set()
    for row in catalog:
        rid = row["resource_id"]
        seen.add(str(rid))
        path = dest_dir / f"{rid}.zip"
        res = results.get(rid)
        base = {
            "resource_id": rid, "dataset_id": row["dataset_id"], "title": row["title"],
            "resource_title": row["resource_title"], "publisher": row["publisher"],
            "licence": row["licence"], "nap_page": row["page_url"], "nap_updated": row["updated"],
            "nap_is_available": row["is_available"],
        }
        if path.exists() and validate_gtfs_zip(path, deep=False)[0]:
            if res and res["recovered"]:
                used = res["used"]
                base.update(status="refreshed" if rid in refresh_ids else "recovered", source_url=used["url"], source_kind=used["kind"],
                            vintage=used.get("snapshot") or row["updated"],
                            attempts=res["attempts"], sha256=res["sha256"], bytes=res["bytes"])
            elif (kept := _carry_forward(previous.get(str(rid)), path)) is not None:
                base.update(kept)  # same bytes as the run that recovered/refreshed it: keep that provenance
            else:
                p = prior.get(str(rid), {})
                base.update(status="present", source_url=p.get("url") or row["url"],
                            source_kind="api-url", vintage=row["updated"],
                            sha256=sha256_file(path), bytes=path.stat().st_size,
                            file_downloaded=datetime.fromtimestamp(path.stat().st_mtime, UTC).strftime("%Y-%m-%d"),
                            stale=is_stale(path, row))
                if res and not res["recovered"]:
                    base["refresh_failed"] = classify_reason(res["attempts"], row["is_available"])
            base["path"] = str(path)
        else:
            attempts = res["attempts"] if res else []
            base.update(status="missing", attempts=attempts,
                        reason=classify_reason(attempts, row["is_available"]))
        feeds.append(base)
    for path in sorted(dest_dir.glob("*.zip")):
        if path.stem in seen:
            continue
        ok, why = validate_gtfs_zip(path, deep=False)
        feeds.append({
            "resource_id": int(path.stem) if path.stem.isdigit() else path.stem,
            "status": "orphan", "path": str(path), "valid_gtfs": ok, "validation": why,
            "sha256": sha256_file(path), "bytes": path.stat().st_size,
            "reason": "resource id absent from the current NAP API catalog (superseded or withdrawn)",
        })
    return feeds


def _summarise(feeds: list[dict], catalog: list[dict], t0: float) -> dict:
    count = {s: sum(f["status"] == s for f in feeds) for s in USABLE + ("missing", "orphan")}
    reasons: dict[str, int] = {}
    for f in feeds:
        if f["status"] == "missing":
            reasons[f["reason"]] = reasons.get(f["reason"], 0) + 1
    return {
        "catalog": len(catalog), **count,
        "usable_catalog_feeds": sum(count[s] for s in USABLE),
        "stale_feeds_on_disk": sum(bool(f.get("stale")) for f in feeds),
        "missing_reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
        "seconds": round(perf_counter() - t0, 1),
    }


def read_manifest(raw_dir: Path) -> dict | None:
    path = Path(raw_dir) / "france" / MANIFEST_NAME
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def manifest_feed_paths(
    raw_dir: Path, statuses: tuple[str, ...] = USABLE,
) -> list[Path]:
    """Zip paths of manifest feeds in ``statuses`` (default: the current catalog's usable feeds)."""
    m = read_manifest(raw_dir)
    if m is None:
        return []
    want = set(statuses)
    return sorted(Path(f["path"]) for f in m["feeds"] if f["status"] in want and f.get("path"))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--limit", type=int, default=None, help="try at most N feeds")
    ap.add_argument("--refresh-stale", action="store_true",
                    help="re-download feeds older than the NAP's current version (old copy kept in _superseded/)")
    args = ap.parse_args()
    summary = harvest(args.raw_dir, workers=args.workers, limit=args.limit, refresh_stale=args.refresh_stale)
    print(json.dumps(summary, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
