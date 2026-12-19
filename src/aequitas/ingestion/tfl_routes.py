"""TfL Unified API bus route geometry ingestion and Haversine length calculation.

Fetches London bus line metadata and inbound/outbound route geometry traces
(``lineStrings``) from the TfL Unified API without an API key, caches raw JSON
responses politely under ``data/raw/tfl/``, records download date and SHA-256
digests in ``manifest.json``, and computes route lengths strictly via Haversine
distance (Decision D07).

Per-route length convention:
    For each TfL line, we compute the Haversine polyline length (in km) for each
    available direction (``outbound`` and ``inbound``) and take the **longer
    direction** (``max``) as canonical ``length_km`` — matching BODS
    ``route_geometry.py``'s max-shape-per-route convention — while also exposing
    ``mean_length_km``, ``min_length_km``, and per-direction lengths. Lines with
    no valid ``lineStrings`` trace stay ``NaN`` (null), never ``0.0``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests
from loguru import logger

TFL_BUS_ROUTES_URL = "https://api.tfl.gov.uk/Line/Mode/bus/Route"
TFL_ROUTE_SEQUENCE_URL = "https://api.tfl.gov.uk/Line/{line_id}/Route/Sequence/{direction}"
DIRECTIONS: tuple[str, str] = ("outbound", "inbound")

USER_AGENT = "aequitas-pipeline/1.0"
LENGTH_AGGREGATION_RULE = "longer_direction_haversine_km"

_EARTH_RADIUS_KM = 6371.0
_CHAIN_GAP_M = 50.0
_TIMEOUT = (15, 60)
_RETRIES = 4
_BACKOFF = 2.0
_sleep = time.sleep  # monkeypatched in tests

TFL_OUTPUT_COLUMNS: list[str] = [
    "tfl_line_id",
    "tfl_line_name",
    "route_short_name_norm",
    "length_km",
    "mean_length_km",
    "min_length_km",
    "n_shapes",
    "inbound_length_km",
    "outbound_length_km",
]


def haversine_km(
    lat1: np.ndarray, lon1: np.ndarray, lat2: np.ndarray, lon2: np.ndarray
) -> np.ndarray:
    """Vectorised Haversine great-circle distance in kilometres (Decision D07)."""
    dlat = np.radians(lat2 - lat1)
    dlon = np.radians(lon2 - lon1)
    a = (
        np.sin(dlat / 2) ** 2
        + np.cos(np.radians(lat1)) * np.cos(np.radians(lat2)) * np.sin(dlon / 2) ** 2
    )
    a = np.clip(a, 0.0, 1.0)
    return 2.0 * _EARTH_RADIUS_KM * np.arcsin(np.sqrt(a))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _safe_line_stem(line_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(line_id).strip())
    return cleaned or "unknown"


def sequence_cache_path(tfl_dir: Path, line_id: str, direction: str) -> Path:
    """Return the cache file path for a line's Route/Sequence JSON."""
    return tfl_dir / "sequences" / f"{_safe_line_stem(line_id)}_{direction}.json"


def normalise_route_name(name: object) -> str:
    """Normalise a TfL line id/name or BODS ``route_short_name`` for joining."""
    if name is None or (isinstance(name, float) and np.isnan(name)):
        return ""
    return str(name).strip().upper()


def _extract_segments(parsed: object) -> list[list[tuple[float, float]]]:
    """Normalise parsed TfL ``lineStrings`` geometry into ``(lat, lon)`` segments.

    TfL returns each ``lineStrings`` item as a JSON-encoded list of MultiLineString
    segments ``[[[lon, lat], ...], ...]``. Also accepts an already-decoded list or
    a single 2D polyline ``[[lon, lat], ...]``.
    """
    if not isinstance(parsed, Sequence) or isinstance(parsed, (str, bytes)) or not parsed:
        return []

    first = parsed[0]
    if (
        isinstance(first, Sequence)
        and not isinstance(first, (str, bytes))
        and len(first) >= 2
        and isinstance(first[0], (int, float))
        and not isinstance(first[0], bool)
    ):
        raw_segments: Sequence = [parsed]
    else:
        raw_segments = parsed

    segments: list[list[tuple[float, float]]] = []
    for raw_seg in raw_segments:
        if not isinstance(raw_seg, Sequence) or isinstance(raw_seg, (str, bytes)):
            continue
        pts: list[tuple[float, float]] = []
        for pt in raw_seg:
            if not isinstance(pt, Sequence) or isinstance(pt, (str, bytes)) or len(pt) < 2:
                continue
            try:
                lon = float(pt[0])
                lat = float(pt[1])
            except (TypeError, ValueError):
                continue
            if not (np.isfinite(lat) and np.isfinite(lon)):
                continue
            if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                pts.append((lat, lon))
        if len(pts) >= 2:
            segments.append(pts)
    return segments


def _segment_length_km(pts: Sequence[tuple[float, float]]) -> float:
    lats = np.array([p[0] for p in pts], dtype=float)
    lons = np.array([p[1] for p in pts], dtype=float)
    return float(haversine_km(lats[:-1], lons[:-1], lats[1:], lons[1:]).sum())


def _point_distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    return float(
        haversine_km(
            np.array([a[0]], dtype=float),
            np.array([a[1]], dtype=float),
            np.array([b[0]], dtype=float),
            np.array([b[1]], dtype=float),
        )[0]
        * 1000.0
    )


def line_string_length_km(line_string: str | Sequence | None) -> float | None:
    """Compute Haversine length in km for one TfL ``lineStrings`` entry.

    Parts inside a ``lineStrings`` entry are treated as alternative traces
    (taking the longest part), unless consecutive parts chain — i.e. the next
    part starts within 50 m of the previous part's end — in which case chained
    parts are summed before taking the longest trace/chain. Returns ``None`` if
    the entry is empty, unparseable, or has no positive-length segment (never
    returns ``0.0``).
    """
    if line_string is None:
        return None
    if isinstance(line_string, str):
        text = line_string.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except ValueError:
            return None
    else:
        parsed = line_string

    segments = _extract_segments(parsed)
    if not segments:
        return None

    chain_lengths: list[float] = []
    current_chain_km = _segment_length_km(segments[0])
    for prev_pts, pts in zip(segments, segments[1:]):
        seg_km = _segment_length_km(pts)
        if _point_distance_m(prev_pts[-1], pts[0]) <= _CHAIN_GAP_M:
            current_chain_km += seg_km
        else:
            chain_lengths.append(current_chain_km)
            current_chain_km = seg_km
    chain_lengths.append(current_chain_km)

    best_km = max(chain_lengths)
    return best_km if best_km > 0.0 else None


def sequence_length_km(payload: Mapping | None) -> float | None:
    """Compute Haversine length in km from a TfL Route/Sequence JSON payload.

    If a direction payload contains multiple ``lineStrings`` variants, takes the
    longest variant (matching canonical max-shape-per-direction). Returns ``None``
    when no valid trace exists.
    """
    if not isinstance(payload, Mapping):
        return None
    line_strings = payload.get("lineStrings")
    if not isinstance(line_strings, Sequence) or isinstance(line_strings, (str, bytes)):
        return None

    lengths = [
        km for entry in line_strings if (km := line_string_length_km(entry)) is not None and km > 0.0
    ]
    return max(lengths) if lengths else None


def _get_json_with_retry(
    session: requests.Session,
    url: str,
    *,
    retries: int = _RETRIES,
    backoff: float = _BACKOFF,
) -> tuple[int, bytes | None]:
    """Fetch JSON bytes politely, respecting HTTP 429 Retry-After and transient errors."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = session.get(url, headers=headers, timeout=_TIMEOUT)
            status = resp.status_code
            if status == 404:
                return 404, None
            if status == 429 or status >= 500 or status == 408:
                wait = backoff * (2**attempt)
                retry_after = resp.headers.get("Retry-After")
                if retry_after is not None:
                    try:
                        wait = max(wait, float(retry_after))
                    except ValueError:
                        pass
                logger.warning("TfL API HTTP {} for {} — retrying in {:.1f}s", status, url, wait)
                if attempt < retries:
                    _sleep(wait)
                    continue
                raise RuntimeError(f"TfL API HTTP {status} for {url} after {retries + 1} attempts")
            if status >= 400:
                raise RuntimeError(f"TfL API HTTP {status} for {url}")
            content = resp.content
            json.loads(content)  # validate JSON before caching
            return status, content
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
            logger.warning(
                "TfL API request attempt {}/{} failed for {}: {}",
                attempt + 1,
                retries + 1,
                url,
                exc,
            )
            if attempt < retries:
                _sleep(backoff * (2**attempt))
    raise RuntimeError(f"TfL API request failed for {url}: {last_exc}") from last_exc


def _existing_download_date(tfl_dir: Path, routes_sha: str) -> tuple[str | None, str | None]:
    """Return existing (download_date, sidecar_fetched_at) if cached bus_routes.json is unchanged."""
    manifest_path = tfl_dir / "manifest.json"
    meta_path = tfl_dir / "bus_routes.json.meta.json"

    sidecar_fetched_at: str | None = None
    sidecar_stamp: str | None = None
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(meta, Mapping) and meta.get("sha256") == routes_sha:
                fa = meta.get("fetched_at")
                if isinstance(fa, str) and fa.strip():
                    sidecar_fetched_at = fa
                st = meta.get("stamp")
                if isinstance(st, str) and st.strip():
                    sidecar_stamp = st
        except (OSError, ValueError):
            pass

    if manifest_path.exists():
        try:
            prev = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(prev, Mapping) and prev.get("bus_routes_sha256") == routes_sha:
                prev_date = prev.get("download_date")
                if isinstance(prev_date, str) and prev_date.strip():
                    return prev_date, sidecar_fetched_at
        except (OSError, ValueError):
            pass

    if sidecar_stamp is not None:
        return sidecar_stamp, sidecar_fetched_at
    return None, None


def _write_tfl_manifest(tfl_dir: Path, routes_path: Path, lines: list[dict]) -> dict:
    """Compute SHA-256 digests and write ``manifest.json`` + ``bus_routes.json.meta.json``."""
    now = datetime.now(timezone.utc)
    fetched_at = now.isoformat(timespec="seconds")

    routes_sha = _sha256_file(routes_path)
    prev_download_date, prev_sidecar_fetched_at = _existing_download_date(tfl_dir, routes_sha)
    download_date = prev_download_date or now.date().isoformat()
    sidecar_fetched_at = prev_sidecar_fetched_at or fetched_at
    seq_dir = tfl_dir / "sequences"
    seq_files = sorted(seq_dir.glob("*.json")) if seq_dir.exists() else []

    files_meta: dict[str, dict[str, object]] = {
        routes_path.name: {"sha256": routes_sha, "size": routes_path.stat().st_size}
    }
    digest_lines: list[str] = []
    for p in seq_files:
        rel = f"sequences/{p.name}"
        sha = _sha256_file(p)
        files_meta[rel] = {"sha256": sha, "size": p.stat().st_size}
        digest_lines.append(f"{rel}:{sha}\n")

    sequences_sha = _sha256_bytes("".join(digest_lines).encode("utf-8"))
    manifest = {
        "source_url": TFL_BUS_ROUTES_URL,
        "download_date": download_date,
        "fetched_at": fetched_at,
        "length_rule": LENGTH_AGGREGATION_RULE,
        "n_lines": len(lines),
        "n_sequences_cached": len(seq_files),
        "bus_routes_sha256": routes_sha,
        "sequences_sha256": sequences_sha,
        "files": files_meta,
    }
    _atomic_write_bytes(
        tfl_dir / "manifest.json",
        json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8"),
    )

    sidecar = {
        "url": TFL_BUS_ROUTES_URL,
        "fetched_at": sidecar_fetched_at,
        "size": routes_path.stat().st_size,
        "sha256": routes_sha,
        "stamp": download_date,
    }
    _atomic_write_bytes(
        tfl_dir / "bus_routes.json.meta.json",
        json.dumps(sidecar, indent=2).encode("utf-8"),
    )
    return manifest


def fetch_tfl_bus_traces(
    tfl_dir: Path,
    *,
    refresh: bool = False,
    delay_s: float = 0.12,
    session: requests.Session | None = None,
) -> dict:
    """Fetch TfL bus line list and inbound/outbound ``lineStrings`` into ``tfl_dir``.

    Uses per-line cached JSON files under ``tfl_dir / "sequences"`` so interrupted
    runs resume cleanly without re-fetching cached lines. Sleeps ``delay_s`` seconds
    between live HTTP requests to respect TfL rate limits.
    """
    tfl_dir.mkdir(parents=True, exist_ok=True)
    routes_path = tfl_dir / "bus_routes.json"
    own_session = session is None
    sess = session or requests.Session()
    made_http_call = False

    try:
        if refresh or not routes_path.exists():
            logger.info("Fetching TfL bus routes list from {}", TFL_BUS_ROUTES_URL)
            _, content = _get_json_with_retry(sess, TFL_BUS_ROUTES_URL)
            if content is None:
                raise RuntimeError("TfL bus routes list returned 404")
            _atomic_write_bytes(routes_path, content)
            made_http_call = True

        lines = json.loads(routes_path.read_text(encoding="utf-8"))
        if not isinstance(lines, list):
            raise ValueError(f"Expected JSON list in {routes_path}, got {type(lines).__name__}")

        fetched_now = 0
        cached_hits = 0
        for idx, line in enumerate(lines, start=1):
            line_id = str(line.get("id", "")).strip()
            if not line_id:
                continue
            for direction in DIRECTIONS:
                seq_path = sequence_cache_path(tfl_dir, line_id, direction)
                if seq_path.exists() and not refresh:
                    cached_hits += 1
                    continue
                if made_http_call and delay_s > 0:
                    _sleep(delay_s)
                url = TFL_ROUTE_SEQUENCE_URL.format(line_id=line_id, direction=direction)
                status, content = _get_json_with_retry(sess, url)
                made_http_call = True
                if status == 404 or content is None:
                    placeholder = json.dumps(
                        {"lineId": line_id, "direction": direction, "lineStrings": [], "_http_status": 404}
                    ).encode("utf-8")
                    _atomic_write_bytes(seq_path, placeholder)
                else:
                    _atomic_write_bytes(seq_path, content)
                fetched_now += 1
            if idx % 100 == 0:
                logger.info(
                    "TfL progress: {}/{} lines ({} fetched, {} cached)",
                    idx,
                    len(lines),
                    fetched_now,
                    cached_hits,
                )

        manifest = _write_tfl_manifest(tfl_dir, routes_path, lines)
        logger.info(
            "TfL cache ready in {}: {} lines, {} sequence files ({} newly fetched, {} cached), sha256={}",
            tfl_dir,
            len(lines),
            manifest["n_sequences_cached"],
            fetched_now,
            cached_hits,
            manifest["bus_routes_sha256"][:12],
        )
        return manifest
    finally:
        if own_session:
            sess.close()


def load_tfl_route_lengths(tfl_dir: Path) -> pd.DataFrame:
    """Load cached TfL bus traces from ``tfl_dir`` and compute Haversine lengths.

    Does NOT make network requests. If ``tfl_dir / "bus_routes.json"`` does not
    exist, returns an empty DataFrame with ``TFL_OUTPUT_COLUMNS`` so London routes
    remain null (``insufficient_data``) until TfL traces are fetched.

    Per-route ``length_km`` is the **longer direction** (``max`` of ``outbound``
    and ``inbound`` Haversine lengths), or ``NaN`` when neither direction has a
    valid positive-length trace.
    """
    routes_path = tfl_dir / "bus_routes.json"
    if not routes_path.exists():
        logger.warning("TfL bus routes cache not found at {} — London lengths remain null", routes_path)
        return pd.DataFrame(columns=TFL_OUTPUT_COLUMNS)

    lines = json.loads(routes_path.read_text(encoding="utf-8"))
    if not isinstance(lines, list) or not lines:
        return pd.DataFrame(columns=TFL_OUTPUT_COLUMNS)

    rows: list[dict[str, object]] = []
    for line in lines:
        line_id = str(line.get("id", "")).strip()
        if not line_id:
            continue
        line_name = str(line.get("name") or line_id).strip()
        dir_lengths: dict[str, float | None] = {}
        for direction in DIRECTIONS:
            seq_path = sequence_cache_path(tfl_dir, line_id, direction)
            if not seq_path.exists():
                dir_lengths[direction] = None
                continue
            try:
                payload = json.loads(seq_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                dir_lengths[direction] = None
                continue
            dir_lengths[direction] = sequence_length_km(payload)

        valid = [v for v in dir_lengths.values() if v is not None and v > 0.0]
        if valid:
            length_km: float = float(max(valid))
            mean_km: float = float(np.mean(valid))
            min_km: float = float(min(valid))
            n_shapes = len(valid)
        else:
            length_km = float("nan")
            mean_km = float("nan")
            min_km = float("nan")
            n_shapes = 0

        rows.append(
            {
                "tfl_line_id": line_id,
                "tfl_line_name": line_name,
                "route_short_name_norm": normalise_route_name(line_name or line_id),
                "length_km": length_km,
                "mean_length_km": mean_km,
                "min_length_km": min_km,
                "n_shapes": n_shapes,
                "inbound_length_km": dir_lengths["inbound"]
                if dir_lengths["inbound"] is not None
                else float("nan"),
                "outbound_length_km": dir_lengths["outbound"]
                if dir_lengths["outbound"] is not None
                else float("nan"),
            }
        )

    df = pd.DataFrame(rows, columns=TFL_OUTPUT_COLUMNS)
    manifest_path = tfl_dir / "manifest.json"
    download_date = "unknown"
    if manifest_path.exists():
        try:
            download_date = json.loads(manifest_path.read_text(encoding="utf-8")).get(
                "download_date", "unknown"
            )
        except (OSError, ValueError):
            pass

    n_valid = int(df["length_km"].notna().sum())
    median_km = float(df["length_km"].median()) if n_valid else float("nan")
    logger.info(
        "TfL route lengths loaded (downloaded {}): {}/{} lines with trace, median {:.2f} km (longer direction)",
        download_date,
        n_valid,
        len(df),
        median_km,
    )
    return df


if __name__ == "__main__":
    from aequitas.core.config import PipelineConfig

    cfg = PipelineConfig()
    fetch_tfl_bus_traces(cfg.raw_dir / "tfl")
