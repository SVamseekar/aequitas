"""Download live open-data snapshots (NaPTAN + BODS) without a cloud account.

Census, IMD, and LSOA boundaries are official releases and are not re-fetched.

Shared robust fetch (also used by IE/NL GTFS downloaders):
- explicit User-Agent, retries with backoff on 5xx/connection errors/short or non-zip bodies
- Range resume within a call, ``.part`` file validated before atomic replace
- conditional refresh via HEAD vs a ``<name>.meta.json`` sidecar
- dated snapshots; previous live file kept as ``<stem>.<old-date><suffix>``
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import requests
from loguru import logger

NAPTAN_URL = "https://naptan.api.dft.gov.uk/v1/access-nodes?dataFormat=csv"
# ONS Open Geography: LSOA (Dec 2021) EW population-weighted centroids
ONS_LSOA_PWC_CSV = (
    "https://open-geography-portalx-ons.hub.arcgis.com/api/download/v1/items/"
    "32729e42d05e4e23bc7e43a36aa4ae8b/csv?layers=0"
)
BODS_URLS = (
    "https://data.bus-data.dft.gov.uk/timetable/download/gtfs-file/all/",
    "https://data.bus-data.dft.gov.uk/timetable/download/bulk_archive",
)

_CHUNK = 8 * 1024 * 1024
_TIMEOUT = (30, 600)
USER_AGENT = "aequitas-pipeline/1.0"
_RETRIES = 3
_BACKOFF = 2.0
_sleep = time.sleep  # tests monkeypatch


class DownloadError(RuntimeError):
    """Download failed after retries or hit a non-retryable status."""


class _Retry(Exception):
    """Internal: retryable failure (5xx, short body, bad zip)."""


@dataclass(frozen=True)
class FetchResult:
    path: Path
    changed: bool
    reason: str
    url: str


def _headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    h = {"User-Agent": USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity"}
    if extra:
        h.update(extra)
    return h


def _validate(path: Path, *, expect_zip: bool, min_bytes: int) -> None:
    size = path.stat().st_size
    if size < min_bytes:
        head = path.read_bytes()[:120] if size < 4096 else b""
        raise ValueError(f"too small ({size} B < {min_bytes} B); body starts {head!r}")
    if expect_zip:
        if not zipfile.is_zipfile(path):
            raise ValueError(f"not a zip ({size} B)")
        with zipfile.ZipFile(path) as zf:
            bad = zf.testzip()
        if bad is not None:
            raise ValueError(f"corrupt zip member {bad!r}")


def _download_part(
    url: str,
    part: Path,
    *,
    expect_zip: bool,
    min_bytes: int,
    retries: int = _RETRIES,
    backoff: float = _BACKOFF,
) -> dict[str, str]:
    """GET url into part with retry/backoff and Range resume; validate. Returns response headers."""
    part.parent.mkdir(parents=True, exist_ok=True)
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            offset = part.stat().st_size if part.exists() else 0
            extra = {"Range": f"bytes={offset}-"} if offset else None
            with requests.get(
                url, stream=True, headers=_headers(extra), timeout=_TIMEOUT, allow_redirects=True
            ) as resp:
                status = resp.status_code
                if status == 416:
                    part.unlink(missing_ok=True)
                    raise _Retry("HTTP 416 (range not satisfiable), restarting")
                if status >= 500 or status in (408, 429):
                    raise _Retry(f"HTTP {status}")
                if status >= 400:
                    raise DownloadError(f"HTTP {status} from {url}")
                resumed = status == 206 and offset > 0
                if not resumed:
                    offset = 0
                length = resp.headers.get("Content-Length")
                expected = int(length) + offset if length and str(length).isdigit() else None
                try:
                    with part.open("ab" if resumed else "wb") as fh:
                        for chunk in resp.iter_content(chunk_size=_CHUNK):
                            if chunk:
                                fh.write(chunk)
                except requests.RequestException as exc:
                    raise _Retry(f"stream broke: {exc}") from exc
                resp_headers = dict(resp.headers.items())
            size = part.stat().st_size
            if expected is not None and size < expected:
                raise _Retry(f"incomplete body ({size}/{expected} B)")
            try:
                _validate(part, expect_zip=expect_zip, min_bytes=min_bytes)
            except ValueError as exc:
                part.unlink(missing_ok=True)
                raise _Retry(f"invalid body: {exc}") from exc
            return resp_headers
        except DownloadError:
            raise
        except (_Retry, requests.RequestException) as exc:
            last = exc
            logger.warning("Download attempt {}/{} failed for {}: {}", attempt + 1, retries + 1, url, exc)
            if attempt < retries:
                _sleep(backoff * (2**attempt))
    part.unlink(missing_ok=True)
    raise DownloadError(f"{url} failed after {retries + 1} attempts: {last}")


def _stream_to(
    url: str,
    dest: Path,
    *,
    expect_zip: bool = False,
    min_bytes: int = 1,
    retries: int = _RETRIES,
    backoff: float = _BACKOFF,
) -> None:
    """Robust download to dest: User-Agent, retries, Range resume, .part then atomic replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.unlink(missing_ok=True)  # never resume a part left by an earlier run (remote may have changed)
    logger.info("Downloading {} → {}", url, dest)
    _download_part(url, tmp, expect_zip=expect_zip, min_bytes=min_bytes, retries=retries, backoff=backoff)
    tmp.replace(dest)
    logger.info("Saved {} ({:.1f} MB)", dest.name, dest.stat().st_size / 1e6)


# --- conditional refresh + sidecar metadata -------------------------------------------------


def meta_path(dest: Path) -> Path:
    return dest.with_name(dest.name + ".meta.json")


def read_meta(dest: Path) -> dict | None:
    try:
        return json.loads(meta_path(dest).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _hdr(headers: dict, name: str) -> str | None:
    for k, v in headers.items():
        if k.lower() == name:
            return v
    return None


def _write_meta(dest: Path, url: str, headers: dict, stamp: str | None) -> dict:
    meta = {
        "url": url,
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "size": dest.stat().st_size,
        "sha256": _sha256(dest),
        "etag": _hdr(headers, "etag"),
        "last_modified": _hdr(headers, "last-modified"),
        "stamp": stamp,
    }
    mp = meta_path(dest)
    tmp = mp.with_name(mp.name + ".tmp")
    tmp.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    os.replace(tmp, mp)
    return meta


def _remote_unchanged(url: str, meta: dict | None) -> tuple[bool, str]:
    """HEAD the URL and compare ETag / Last-Modified / size with the sidecar."""
    if not meta:
        return False, "no metadata sidecar"
    if meta.get("url") != url:
        return False, "source URL changed"
    try:
        resp = requests.head(url, headers=_headers(), timeout=_TIMEOUT, allow_redirects=True)
    except requests.RequestException as exc:
        return False, f"HEAD failed ({exc})"
    if resp.status_code >= 400:
        return False, f"HEAD returned {resp.status_code}"
    etag = _hdr(resp.headers, "etag")
    if etag and meta.get("etag"):
        same = etag == meta["etag"]
        return same, f"ETag {'same' if same else 'differs'}"
    lm = _hdr(resp.headers, "last-modified")
    if lm and meta.get("last_modified"):
        same = lm == meta["last_modified"]
        return same, f"Last-Modified {'same' if same else 'differs'}"
    return False, "remote exposes no usable validators"


def _live_problem(dest: Path, *, expect_zip: bool, min_bytes: int, meta: dict | None = None) -> str | None:
    """Why the local file cannot be trusted, or None when it is intact. Checked before any ETag is trusted.

    Size must reach ``min_bytes`` and, when a sidecar records one, equal the recorded size (a
    truncated or swapped file). A zip must open and list its members (central directory), which
    catches truncation without a full CRC pass over multi-GB archives.
    """
    try:
        if not dest.exists():
            return "live file missing"
        size = dest.stat().st_size
        if size < min_bytes:
            return f"live file too small ({size} < {min_bytes} bytes)"
        recorded = (meta or {}).get("size")
        if isinstance(recorded, int) and recorded != size:
            return f"live size {size} differs from sidecar size {recorded}"
        if expect_zip:
            try:
                with zipfile.ZipFile(dest) as zf:
                    zf.infolist()
            except (zipfile.BadZipFile, OSError, EOFError):
                return "live file is not a valid zip"
        return None
    except OSError as exc:
        return f"live file unreadable ({exc})"


def _archive_old(dest: Path, meta: dict | None) -> Path | None:
    """Preserve previous live regular file as <stem>.<old-date><suffix> (hardlink; never delete)."""
    if dest.is_symlink() or not dest.exists():
        return None  # symlink target stays in its dated snapshot
    old = None
    if meta and meta.get("fetched_at"):
        old = str(meta["fetched_at"])[:10].replace("-", "")
    if not old:
        old = datetime.fromtimestamp(dest.stat().st_mtime, timezone.utc).strftime("%Y%m%d")
    arch = dest.with_name(f"{dest.stem}.{old}{dest.suffix}")
    if arch.exists():
        arch = dest.with_name(f"{dest.stem}.{old}-{datetime.now(timezone.utc):%H%M%S}{dest.suffix}")
    try:
        os.link(dest, arch)
    except OSError:
        shutil.copy2(dest, arch)
    logger.info("Kept previous {} as {}", dest.name, arch.name)
    return arch


def fetch_validated(
    url: str,
    dest: Path,
    *,
    refresh: bool = True,
    expect_zip: bool = True,
    min_bytes: int = 1,
    snapshot_dir: Path | None = None,
    stamp: str | None = None,
    retries: int = _RETRIES,
    backoff: float = _BACKOFF,
) -> FetchResult:
    """Fetch url to live path dest; touch dest only after the new file validates.

    refresh=True: HEAD vs sidecar; re-download unless remote provably unchanged.
    refresh=False: keep any valid existing file.
    snapshot_dir: new file lands there and dest becomes a symlink to it (copy fallback).
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    meta = read_meta(dest)
    problem = _live_problem(dest, expect_zip=expect_zip, min_bytes=min_bytes, meta=meta)
    if problem is None:
        if not refresh:
            logger.info("{}: keeping existing file (refresh=False)", dest.name)
            return FetchResult(dest, False, "refresh disabled", url)
        unchanged, why = _remote_unchanged(url, meta)
        if unchanged:
            logger.info("{}: unchanged at source ({}); keeping live file", dest.name, why)
            return FetchResult(dest, False, why, url)
        reason = why
    else:
        reason = problem  # never trust an ETag match for a local file that fails validation
    logger.info("{}: re-download needed ({})", dest.name, reason)

    part_dir = snapshot_dir if snapshot_dir is not None else dest.parent
    part_dir.mkdir(parents=True, exist_ok=True)
    part = part_dir / (dest.name + ".part")
    part.unlink(missing_ok=True)
    headers = _download_part(
        url, part, expect_zip=expect_zip, min_bytes=min_bytes, retries=retries, backoff=backoff
    )

    # validated: only now touch the live path
    _archive_old(dest, meta)
    if snapshot_dir is not None:
        final = snapshot_dir / dest.name
        if final.exists():
            final = snapshot_dir / f"{dest.stem}.{datetime.now(timezone.utc):%H%M%S}{dest.suffix}"
        os.replace(part, final)
        tmp_link = dest.with_name(dest.name + ".lnk")
        tmp_link.unlink(missing_ok=True)
        try:
            tmp_link.symlink_to(final.resolve())
            os.replace(tmp_link, dest)
        except OSError:
            tmp_link.unlink(missing_ok=True)
            tmp_copy = dest.with_name(dest.name + ".tmpcopy")
            shutil.copy2(final, tmp_copy)
            os.replace(tmp_copy, dest)
    else:
        os.replace(part, dest)
    _write_meta(dest, url, headers, stamp)
    logger.info("{}: refreshed from {} ({:.1f} MB)", dest.name, url, dest.stat().st_size / 1e6)
    return FetchResult(dest, True, reason, url)


def refresh_gtfs_zip(
    urls: tuple[str, ...] | list[str],
    live: Path,
    *,
    raw_dir: Path,
    source: str,
    stamp: str | None = None,
    refresh: bool = True,
    min_bytes: int = 1_000_000,
    retries: int = _RETRIES,
    backoff: float = _BACKOFF,
) -> FetchResult:
    """Fetch a GTFS zip into data/raw/snapshots/<stamp>/<source>/ and point live at it."""
    stamp = stamp or datetime.now(timezone.utc).strftime("%Y%m%d")
    snap = raw_dir / "snapshots" / stamp / source
    errors: list[str] = []
    for url in urls:
        try:
            return fetch_validated(
                url,
                live,
                refresh=refresh,
                expect_zip=True,
                min_bytes=min_bytes,
                snapshot_dir=snap,
                stamp=stamp,
                retries=retries,
                backoff=backoff,
            )
        except DownloadError as exc:
            errors.append(str(exc))
            logger.warning("{} URL failed: {}", source, exc)
    raise DownloadError(f"All {source} URLs failed: " + " | ".join(errors))


def download_naptan(raw_dir: Path, stamp: str) -> Path:
    """Fetch NaPTAN CSV (often wrapped in a zip) and expose Stops.csv for ingest."""
    snap = raw_dir / "snapshots" / stamp / "naptan"
    snap.mkdir(parents=True, exist_ok=True)
    payload = snap / "naptan_download.bin"
    _stream_to(NAPTAN_URL, payload)

    dest_dir = raw_dir / "naptan"
    dest_dir.mkdir(parents=True, exist_ok=True)

    if zipfile.is_zipfile(payload):
        with zipfile.ZipFile(payload) as zf:
            names = zf.namelist()
            stop_name = next(
                (n for n in names if Path(n).name.lower() in {"stops.csv", "naptancsv.csv"}),
                None,
            )
            if stop_name is None:
                raise FileNotFoundError(f"No Stops.csv in NaPTAN zip: {names[:12]}")
            extracted = snap / Path(stop_name).name
            with zf.open(stop_name) as src, extracted.open("wb") as out:
                shutil.copyfileobj(src, out)
            csv_path = extracted
    else:
        csv_path = snap / "Stops.csv"
        shutil.copy2(payload, csv_path)

    for name in ("Stops.csv", "NaPTANcsv.csv"):
        target = dest_dir / name
        if target.exists() or target.is_symlink():
            target.unlink()
        shutil.copy2(csv_path, target)
    return dest_dir / "NaPTANcsv.csv"


def download_bods(raw_dir: Path, stamp: str, *, refresh: bool = True) -> Path:
    """Fetch the national BODS GTFS bulk zip and point ingest at it (latest, validated)."""
    live = raw_dir / "bods" / "bods_gtfs_all.zip"
    res = refresh_gtfs_zip(
        BODS_URLS,
        live,
        raw_dir=raw_dir,
        source="bods",
        stamp=stamp,
        refresh=refresh,
        min_bytes=10_000_000,
    )
    return res.path


def free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def require_disk(path: Path, needed_gb: float = 40.0) -> None:
    free_gb = free_bytes(path) / 1e9
    if free_gb < needed_gb:
        raise RuntimeError(
            f"Need {needed_gb:.0f} GB free for a BODS refresh; {path} has {free_gb:.1f} GB"
        )
