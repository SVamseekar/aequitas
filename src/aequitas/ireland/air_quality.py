"""2022 PM2.5 and NO2 concentrations in ug/m3 for Ireland Small Areas.

Source priority:
1. OEMC / EEA-HE RIMM 1 km Europe annual COGs (Zenodo 19566932, CC-BY-4.0, EPSG:3035).
2. EEA 1 km annual PM2.5 / NO2 interpolated GeoTIFF grids (sdi.eea.europa.eu; fallback).
3. EPA Ireland gridded GeoTIFFs if published.
4. EPA Ireland / airquality.ie 2022 annual mean station measurements (ug/m3; also kept
   as an independent IDW cross-check column when gridded data is used).
"""

from __future__ import annotations

import re
import shutil
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from tempfile import TemporaryDirectory
from warnings import catch_warnings, simplefilter

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
import requests
import shapely
from loguru import logger
from pyproj import Transformer
from rasterio.enums import ColorInterp
from rasterio.errors import NotGeoreferencedWarning
from rasterio.transform import from_bounds
from rasterio.warp import transform_bounds
from rasterio.windows import Window
from rasterio.windows import from_bounds as window_from_bounds
from scipy.spatial import cKDTree

from aequitas.ingestion.download import _sha256, _stream_to, _write_meta
from aequitas.intelligence.calculators import calculate_correlation

EEA_RIMM_RECORD_URL = "https://zenodo.org/records/19566932"
EEA_RIMM_DOI = "10.5281/zenodo.19566932"
EEA_RIMM_LICENCE = "CC-BY-4.0"
EEA_RIMM_CRS = "EPSG:3035"
EEA_RIMM_URLS = {
    "pm25": (
        "https://zenodo.org/api/records/19566932/files/"
        "COGs_pm2p5_1km_annual_eu_v20250306.zip/content",
    ),
    "no2": (
        "https://zenodo.org/api/records/19566932/files/"
        "COGs_no2_1km_annual_eu_v20250306.zip/content",
    ),
}

EEA_SDI_INTERPOLATED_URL = "https://sdi.eea.europa.eu/data/f868acfe-5b65-449e-b7d1-e633d7110e52"
EEA_INTERPOLATED_URLS = {
    "pm25": (
        EEA_SDI_INTERPOLATED_URL,
        "https://sdi.eea.europa.eu/data/c5b053c0-5999-416b-956c-68abf3b4492c",
    ),
    "no2": (EEA_SDI_INTERPOLATED_URL,),
}
EPA_GEOTIFF_URLS = {
    "pm25": ("https://epa-vito-outputs.s3.eu-west-1.amazonaws.com/annual/PM25_2022.tif",),
    "no2": ("https://epa-vito-outputs.s3.eu-west-1.amazonaws.com/annual/NO2_2022.tif",),
}

EPA_MONITORS_URL = "https://airquality.ie/assets/php/get-monitors.php"
EPA_READINGS_URL = "https://airquality.ie/readings"
AIR_QUALITY_YEAR = 2022
MIN_STATION_HOURS = 4_380  # >= 50% of 8,760 hours in 2022 (includes 70% sites, drops Dec-only).
STATION_COVERAGE_RADIUS_M = 25_000.0
PM25_COVERAGE_RADIUS_M = 25_000.0
NO2_COVERAGE_RADIUS_M = 10_000.0
STATION_RADII_M = {"pm25": PM25_COVERAGE_RADIUS_M, "no2": NO2_COVERAGE_RADIUS_M}
IDW_POWER = 2.0
AQ_GAP_FILL_M = 3_000.0
AQ_GAP_FILL_FLAG = "nearest_cell_<=3km"
_STATION_COLUMNS = (
    "station_code",
    "location",
    "lat",
    "lon",
    "pm25_hours",
    "pm25_ugm3",
    "no2_hours",
    "no2_ugm3",
    "source_url",
)

# Legacy EPA LIFE Emerald PNG overlay constants retained for validation tests.
EPA_MAPS_PAGE = "https://airquality.ie/annual-maps"
EPA_ANNUAL_MAP = "https://epa-vito-outputs.s3.eu-west-1.amazonaws.com/annual/{}_2022.png"
_BOUNDS = (-12.096, 51.1435, -5.303, 55.648)
_PALETTE = [
    (0, 112, 255),
    (115, 152, 255),
    (216, 222, 228),
    (255, 255, 0),
    (255, 206, 0),
    (255, 122, 0),
    (255, 0, 0),
]
EPA_BANDS = {
    "pm25": ("<5", "5–6", "6–8", "8–10", "10–12", "12–15"),
    "no2": ("<5", "5–10", "10–15", "15–20", "20–30", "30–40", ">40"),
}
_EXPECTED_CITY_BANDS = {
    "pm25": [4.0, 5.0, 4.0],
    "no2": [5.0, 4.0, 2.0],
}


def _open_overlay(path: Path) -> rasterio.DatasetReader:
    with catch_warnings():
        simplefilter("ignore", NotGeoreferencedWarning)
        image = rasterio.open(path)
    if (
        image.driver != "PNG"
        or image.colorinterp
        != (
            ColorInterp.red,
            ColorInterp.green,
            ColorInterp.blue,
            ColorInterp.alpha,
        )
        or image.width * image.height > 250_000_000
    ):
        image.close()
        raise ValueError("Expected an EPA RGBA annual map PNG")
    return image


def validate_epa_overlay(path: Path, pollutant: str) -> None:
    with _open_overlay(path) as image:
        if (image.width, image.height) != (14_359, 15_999):
            raise ValueError(
                "EPA annual map dimensions changed. Verify its overlay georeferencing."
            )
    check = pd.DataFrame({"lon": [-6.2603, -8.4756, -9.05], "lat": [53.3498, 51.8985, 53.27]})
    got = sample_epa_bands(check, path, pollutant).tolist()
    expected = _EXPECTED_CITY_BANDS[pollutant]
    if got != expected:
        raise ValueError(
            f"EPA {pollutant} map bands shifted at Dublin/Cork/Galway: expected {expected}, got {got}"
        )


def sample_epa_bands(points: pd.DataFrame, path: Path, pollutant: str) -> pd.Series:
    """Return legend band numbers. Transparent and unrecognised pixels stay null."""
    projection = Transformer.from_crs(4326, 3857, always_xy=True)
    limits = projection.transform_bounds(*_BOUNDS)
    x, y = projection.transform(points["lon"].to_numpy(), points["lat"].to_numpy())
    bands = np.full(len(points), np.nan)
    palette = _PALETTE[: len(EPA_BANDS[pollutant])]
    with _open_overlay(path) as image:
        convert = from_bounds(*limits, image.width, image.height)
        col, row = (~convert) * (x, y)
        valid = (col >= 0) & (col < image.width) & (row >= 0) & (row < image.height)
        indices = np.flatnonzero(valid)
        rows, cols = row[valid].astype(int), col[valid].astype(int)
        strips = rows // 256
        for strip in np.unique(strips):
            selected = strips == strip
            top = int(strip) * 256
            data = image.read(window=Window(0, top, image.width, min(256, image.height - top)))
            rgba = data[:, rows[selected] - top, cols[selected]].T
            for band, rgb in enumerate(palette, 1):
                match = np.all(rgba[:, :3] == rgb, axis=1) & (rgba[:, 3] == 255)
                bands[indices[selected][match]] = band
    return pd.Series(bands, index=points.index)


def validate_concentration_raster(path: Path) -> None:
    """Ensure a concentration GeoTIFF is georeferenced and contains numeric values."""
    with rasterio.open(path) as src:
        if src.driver == "PNG" or src.crs is None or src.count < 1:
            raise ValueError(f"Expected a georeferenced concentration raster: {path.name}")
        if np.issubdtype(np.dtype(src.dtypes[0]), np.uint8) and src.count >= 3:
            raise ValueError(f"Expected numeric concentration band, not RGB image: {path.name}")
        sample_win = Window(0, 0, min(512, src.width), min(512, src.height))
        arr = src.read(1, window=sample_win, masked=True).astype(float).filled(np.nan)
        finite = arr[np.isfinite(arr)]
        if finite.size and ((finite < 0).all() or (finite > 500).any()):
            raise ValueError(f"Implausible concentration values in {path.name}")


def zonal_mean_raster(boundaries: gpd.GeoDataFrame, raster_path: Path) -> pd.Series:
    """Compute area-weighted zonal mean (ug/m3) per SA polygon; null outside valid coverage."""
    if boundaries.empty:
        return pd.Series(dtype=float, index=boundaries.index)
    validate_concentration_raster(raster_path)
    with rasterio.open(raster_path) as src:
        sa = boundaries.to_crs(src.crs)
        minx, miny, maxx, maxy = sa.total_bounds
        raw_win = window_from_bounds(minx, miny, maxx, maxy, transform=src.transform)
        col_off = max(0, int(np.floor(raw_win.col_off)) - 1)
        row_off = max(0, int(np.floor(raw_win.row_off)) - 1)
        col_end = min(src.width, int(np.ceil(raw_win.col_off + raw_win.width)) + 1)
        row_end = min(src.height, int(np.ceil(raw_win.row_off + raw_win.height)) + 1)
        if col_end <= col_off or row_end <= row_off:
            return pd.Series(np.nan, index=boundaries.index, dtype=float)
        win = Window(col_off, row_off, col_end - col_off, row_end - row_off)
        arr = src.read(1, window=win, masked=True).astype(float).filled(np.nan)
        arr = np.where(np.isfinite(arr) & (arr >= 0), arr, np.nan)
        win_transform = src.window_transform(win)

    rows, cols = np.nonzero(np.isfinite(arr))
    if len(rows) == 0:
        return pd.Series(np.nan, index=boundaries.index, dtype=float)
    vals = arr[rows, cols]
    x0, y0 = rasterio.transform.xy(win_transform, rows, cols, offset="ul")
    x1, y1 = rasterio.transform.xy(win_transform, rows, cols, offset="lr")
    x0, x1 = np.asarray(x0, dtype=float), np.asarray(x1, dtype=float)
    y0, y1 = np.asarray(y0, dtype=float), np.asarray(y1, dtype=float)
    pixel_boxes = shapely.box(
        np.minimum(x0, x1), np.minimum(y0, y1), np.maximum(x0, x1), np.maximum(y0, y1)
    )
    sa_geom = shapely.make_valid(sa.geometry.to_numpy())
    sa_ix, px_ix = shapely.STRtree(pixel_boxes).query(sa_geom, predicate="intersects")
    if len(sa_ix) == 0:
        return pd.Series(np.nan, index=boundaries.index, dtype=float)
    overlap = shapely.area(shapely.intersection(sa_geom[sa_ix], pixel_boxes[px_ix]))
    keep = overlap > 0
    if not keep.any():
        return pd.Series(np.nan, index=boundaries.index, dtype=float)
    sa_ix, px_ix, overlap = sa_ix[keep], px_ix[keep], overlap[keep]
    weighted = pd.DataFrame(
        {"sa_ix": sa_ix, "wv": vals[px_ix] * overlap, "w": overlap}
    ).groupby("sa_ix", sort=False).sum()
    means = weighted["wv"] / weighted["w"].where(weighted["w"] > 0)
    out = np.full(len(boundaries), np.nan, dtype=float)
    out[means.index.to_numpy(dtype=int)] = means.to_numpy(dtype=float)
    return pd.Series(out, index=boundaries.index, dtype=float)


def nearest_cells_for_gaps(boundaries: gpd.GeoDataFrame, raster_path: Path) -> pd.Series:
    """Find the nearest valid cell centre within 3 km of each supplied Small Area centroid."""
    out = pd.Series(np.nan, index=boundaries.index, dtype=float)
    centroids = shapely.centroid(shapely.make_valid(boundaries.to_crs(2157).geometry.to_numpy()))
    valid = ~shapely.is_empty(centroids) & ~shapely.is_missing(centroids)
    if not valid.any():
        return out
    x, y = shapely.get_x(centroids[valid]), shapely.get_y(centroids[valid])
    with rasterio.open(raster_path) as src:
        bounds = transform_bounds(
            "EPSG:2157", src.crs, x.min() - AQ_GAP_FILL_M, y.min() - AQ_GAP_FILL_M,
            x.max() + AQ_GAP_FILL_M, y.max() + AQ_GAP_FILL_M,
        )
        bounds_window = window_from_bounds(*bounds, transform=src.transform)
        left = max(0, int(np.floor(bounds_window.col_off)))
        top = max(0, int(np.floor(bounds_window.row_off)))
        right = min(src.width, int(np.ceil(bounds_window.col_off + bounds_window.width)))
        bottom = min(src.height, int(np.ceil(bounds_window.row_off + bounds_window.height)))
        if right <= left or bottom <= top:
            return out
        window = Window(left, top, right - left, bottom - top)
        cells = src.read(1, window=window, masked=True).astype(float).filled(np.nan)
        rows, cols = np.nonzero(np.isfinite(cells) & (cells >= 0))
        if not len(rows):
            return out
        cx, cy = rasterio.transform.xy(src.window_transform(window), rows, cols)
        cx, cy = Transformer.from_crs(src.crs, 2157, always_xy=True).transform(cx, cy)

    distances, nearest = cKDTree(np.column_stack((cx, cy))).query(np.column_stack((x, y)))
    nearby = distances <= AQ_GAP_FILL_M
    out.iloc[np.flatnonzero(valid)[nearby]] = cells[rows[nearest[nearby]], cols[nearest[nearby]]]
    return out


_NON_CONCENTRATION_TAGS = ("uncert", "rmse", "error", "variance", "population", "pse_")


def _matches_pollutant_and_year(name: str, pollutant: str, year: int = AIR_QUALITY_YEAR) -> bool:
    lower = name.lower()
    if not lower.endswith((".tif", ".tiff")):
        return False
    stem = Path(name).stem.lower()
    if any(tag in stem for tag in _NON_CONCENTRATION_TAGS):
        return False
    if str(year) not in stem:
        return False
    norm = stem.replace(".", "").replace("_", "").replace("-", "")
    tokens = ("pm25", "pm2p5") if pollutant == "pm25" else ("no2",)
    return any(tok in norm for tok in tokens)


def _select_geotiff_member(
    names: list[str], pollutant: str, *, year: int = AIR_QUALITY_YEAR
) -> str | None:
    tifs = sorted(
        n
        for n in names
        if n.lower().endswith((".tif", ".tiff"))
        and not any(tag in Path(n).stem.lower() for tag in _NON_CONCENTRATION_TAGS)
    )
    if not tifs:
        return None
    year_pol = [n for n in tifs if _matches_pollutant_and_year(n, pollutant, year)]
    if year_pol:
        return year_pol[0]
    tokens = ("pm25", "pm2p5") if pollutant == "pm25" else ("no2",)
    pol_only = [
        n
        for n in tifs
        if any(tok in Path(n).stem.lower().replace(".", "").replace("_", "").replace("-", "") for tok in tokens)
    ]
    if len(pol_only) == 1:
        return pol_only[0]
    if len(tifs) == 1:
        return tifs[0]
    return None


def _extract_geotiff_from_download(
    downloaded: Path, target: Path, pollutant: str, *, rimm: bool = False
) -> str | None:
    """Extract the target pollutant/year GeoTIFF into `target`; return source member name or None."""
    if zipfile.is_zipfile(downloaded):
        with zipfile.ZipFile(downloaded) as zf:
            if rimm:
                matches = [n for n in zf.namelist() if _matches_pollutant_and_year(n, pollutant)]
                chosen = matches[0] if len(matches) == 1 else None
            else:
                chosen = _select_geotiff_member(zf.namelist(), pollutant)
            if not chosen:
                return None
            with zf.open(chosen) as src_fh, target.open("wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh)
        member_name = Path(chosen).name
    elif not rimm:
        with downloaded.open("rb") as source:
            head = source.read(4)
        if head not in (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"):
            return None
        downloaded.replace(target)
        member_name = target.name
    else:
        return None
    validate_concentration_raster(target)
    if rimm:
        _validate_rimm_grid(target)
    return member_name


def _validate_rimm_grid(path: Path) -> None:
    with rasterio.open(path) as src:
        if src.crs != EEA_RIMM_CRS or (src.transform.a, src.transform.e) != (1000, -1000) or (
            src.transform.b != 0 or src.transform.d != 0
        ):
            raise ValueError(f"Expected a north-up 1 km {EEA_RIMM_CRS} grid: {path.name}")


def _try_download_geotiffs(
    raw_dir: Path,
    prefix: str,
    urls_by_pollutant: dict[str, tuple[str, ...]],
) -> dict[str, Path] | None:
    raw_dir.mkdir(parents=True, exist_ok=True)
    rimm = prefix == "eea_rimm"
    resolved: dict[str, Path] = {}
    with TemporaryDirectory(dir=raw_dir) as stage:
        stage_dir = Path(stage)
        for pollutant, urls in urls_by_pollutant.items():
            default_name = f"{prefix}_{pollutant}_{AIR_QUALITY_YEAR}.tif"
            for url in urls:
                tmp_dl = stage_dir / f"{prefix}_{pollutant}.download"
                tmp_tif = stage_dir / default_name
                try:
                    _stream_to(url, tmp_dl, retries=1)
                    member_name = _extract_geotiff_from_download(tmp_dl, tmp_tif, pollutant, rimm=rimm)
                    if not member_name:
                        raise ValueError(f"Response from {url} is not a valid {pollutant} GeoTIFF")
                    dest = raw_dir / (member_name if rimm else default_name)
                    digest = _sha256(tmp_tif)
                    tmp_tif.replace(dest)
                    meta = _write_meta(dest, url, {}, None)
                    if meta["sha256"] != digest:
                        raise ValueError(f"SHA-256 changed after writing {dest.name}")
                    resolved[pollutant] = dest
                    break
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Grid air quality fetch failed ({} / {}): {}", pollutant, url, exc)
                finally:
                    tmp_dl.unlink(missing_ok=True)
                    tmp_tif.unlink(missing_ok=True)
            if pollutant not in resolved:
                return None
    return resolved


def find_eea_rimm_rasters(
    raw_dir: Path, *, year: int = AIR_QUALITY_YEAR
) -> dict[str, Path]:
    """Return verified 2022 PM2.5 and NO2 EEA-HE RIMM COGs under `raw_dir / 'eea_rimm'`."""
    from aequitas.ireland.download import verified_ie1_file

    rimm_dir = raw_dir / "eea_rimm"
    if not rimm_dir.is_dir():
        return {}
    candidates = sorted(
        p for p in rimm_dir.iterdir() if p.is_file() and p.suffix.lower() in {".tif", ".tiff"}
    )
    found: dict[str, Path] = {}
    for pollutant in ("pm25", "no2"):
        matches = [p for p in candidates if _matches_pollutant_and_year(p.name, pollutant, year)]
        for path in matches:
            verified = verified_ie1_file(path)
            if verified is not None:
                _validate_rimm_grid(verified)
                found[pollutant] = verified
                break
    return found if set(found) == {"pm25", "no2"} else {}


def download_eea_rimm(
    raw_dir: Path, *, refresh: bool = False
) -> dict[str, Path] | None:
    """Ensure the 2022 PM2.5 and NO2 EEA-HE RIMM COGs exist under `raw_dir / 'eea_rimm'`."""
    if not refresh:
        existing = find_eea_rimm_rasters(raw_dir)
        if existing:
            return existing
    return _try_download_geotiffs(raw_dir / "eea_rimm", "eea_rimm", EEA_RIMM_URLS)


def _parse_airquality_ie_html(
    html: str, *, year: int = AIR_QUALITY_YEAR
) -> dict[str, tuple[int, float]]:
    """Extract `year` distinct-hour counts and annual means (ug/m3) from station HTML."""
    res: dict[str, tuple[int, float]] = {}
    for chunk in html.split("type: 'line'")[1:]:
        m_name = re.search(r"name:\s*'([^']+)'", chunk)
        idx = chunk.find("data: [")
        if not m_name or idx == -1:
            continue
        end = chunk.find("//endforeach", idx)
        if end == -1:
            end = len(chunk)
        label = re.sub(r"<[^>]+>", "", m_name.group(1)).strip().upper()
        key = "pm25" if label in {"PM2.5", "PM25"} else ("no2" if label == "NO2" else None)
        if key is None:
            continue
        hourly: dict[tuple[int, int, int, int], list[float]] = {}
        for yr_s, mo_s, dy_s, hr_s, val_s in re.findall(
            r"Date\.UTC\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)[^)]*\)\s*,\s*([-0-9.]+)\s*\]",
            chunk[idx:end],
        ):
            if int(yr_s) != year:
                continue
            val = float(val_s)
            if np.isfinite(val) and val >= 0:
                hourly.setdefault((int(yr_s), int(mo_s), int(dy_s), int(hr_s)), []).append(val)
        if hourly:
            hour_means = [float(np.mean(vs)) for vs in hourly.values()]
            res[key] = (len(hourly), round(float(np.mean(hour_means)), 4))
    return res


def _is_readings_page(html: str) -> bool:
    return "Highcharts" in html or "type: 'line'" in html or "Readings" in html


def _fetch_station_row(monitor: dict) -> dict:
    code = str(monitor.get("code") or "")
    if not code.startswith("EPA-"):
        raise ValueError(f"Expected EPA-* station code, got {code!r}")
    lat = pd.to_numeric(monitor.get("latitude"), errors="coerce")
    lon = pd.to_numeric(monitor.get("longitude"), errors="coerce")
    if not (np.isfinite(lat) and np.isfinite(lon)):
        raise RuntimeError(f"Invalid coordinates for airquality.ie station {code}")
    url = f"{EPA_READINGS_URL}?station={code}&dateFrom=01+Jan+{AIR_QUALITY_YEAR}&dateTo=31+Dec+{AIR_QUALITY_YEAR}"
    for attempt in range(3):
        try:
            resp = requests.get(url, timeout=(10, 45))
            if resp.status_code == 200:
                parsed = _parse_airquality_ie_html(resp.text, year=AIR_QUALITY_YEAR)
                if parsed or _is_readings_page(resp.text):
                    pm_h, pm_v = parsed.get("pm25", (0, np.nan))
                    no_h, no_v = parsed.get("no2", (0, np.nan))
                    return {
                        "station_code": code,
                        "location": str(monitor.get("location") or code),
                        "lat": float(lat),
                        "lon": float(lon),
                        "pm25_hours": pm_h,
                        "pm25_ugm3": pm_v,
                        "no2_hours": no_h,
                        "no2_ugm3": no_v,
                        "source_url": url,
                    }
        except requests.RequestException:
            pass
        time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"Failed to fetch airquality.ie {AIR_QUALITY_YEAR} readings for {code}")


def download_airquality_ie_stations(dest: Path) -> Path:
    """Fetch 2022 EPA national station annual means (ug/m3) from airquality.ie."""
    resp = requests.get(
        EPA_MONITORS_URL, headers={"Referer": "https://airquality.ie/"}, timeout=20
    )
    resp.raise_for_status()
    monitors = [m for m in resp.json() if str(m.get("code") or "").startswith("EPA-")]
    if not monitors:
        raise RuntimeError("No EPA-* stations returned from airquality.ie")
    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_fetch_station_row, m) for m in monitors]
        for fut in as_completed(futs):
            rows.append(fut.result())
    expected_codes = {str(m["code"]) for m in monitors}
    df = pd.DataFrame(rows, columns=list(_STATION_COLUMNS)).sort_values("station_code")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as stage:
        tmp = Path(stage) / dest.name
        df.to_csv(tmp, index=False)
        validate_airquality_stations(tmp, expected_codes=expected_codes)
        digest = _sha256(tmp)
        tmp.replace(dest)
        meta = _write_meta(dest, EPA_MONITORS_URL, {}, None)
        if meta["sha256"] != digest:
            raise ValueError(f"SHA-256 changed after writing {dest.name}")
    logger.info("Saved {} 2022 EPA Ireland stations -> {}", len(df), dest)
    return dest


def read_airquality_stations(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, usecols=list(_STATION_COLUMNS))
    for col in ("lat", "lon", "pm25_hours", "pm25_ugm3", "no2_hours", "no2_ugm3"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def validate_airquality_stations(
    path: Path, *, min_stations: int = 15, expected_codes: set[str] | None = None
) -> None:
    df = read_airquality_stations(path)
    if df.empty or df["station_code"].isna().any() or not df["station_code"].is_unique:
        raise ValueError(f"Invalid station identifiers in {path.name}")
    if expected_codes is not None:
        missing = sorted(expected_codes - set(df["station_code"].astype(str)))
        if missing:
            raise ValueError(
                f"Missing {len(missing)} EPA station(s) in {path.name}: {missing[:5]}"
            )
    if not (df["lat"].between(51.0, 55.6).all() and df["lon"].between(-11.0, -5.5).all()):
        raise ValueError(f"Station coordinates outside Ireland in {path.name}")
    for pol in ("pm25", "no2"):
        valid = df[f"{pol}_hours"].ge(MIN_STATION_HOURS) & df[f"{pol}_ugm3"].ge(0)
        if int(valid.sum()) < min_stations:
            raise ValueError(
                f"Insufficient {pol} station coverage ({int(valid.sum())} < {min_stations}) in {path.name}"
            )


def _eligible_stations(stations: pd.DataFrame, pollutant: str, min_hours: int) -> pd.DataFrame:
    values = stations[f"{pollutant}_ugm3"]
    valid = stations.loc[
        stations[f"{pollutant}_hours"].ge(min_hours)
        & np.isfinite(values) & values.ge(0)
        & np.isfinite(stations["lon"]) & np.isfinite(stations["lat"])
    ]
    if pollutant == "no2" and "station_type" in valid and valid["station_type"].notna().any():
        types = valid["station_type"].astype("string").str.lower()
        return valid.loc[types.str.contains("background|suburban", na=False)]
    return valid


def _station_points(stations: pd.DataFrame) -> np.ndarray:
    transform = Transformer.from_crs(4326, 2157, always_xy=True)
    x, y = transform.transform(stations["lon"].to_numpy(), stations["lat"].to_numpy())
    return shapely.points(x, y)


def _station_idw(
    targets: np.ndarray,
    station_points: np.ndarray,
    values: np.ndarray,
    radius_m: float,
    power: float = IDW_POWER,
    *,
    leave_one_out: bool = False,
) -> np.ndarray:
    """Interpolate signed or unsigned values in Irish Transverse Mercator."""
    target_ix, station_ix = shapely.STRtree(station_points).query(
        targets, predicate="dwithin", distance=radius_m
    )
    keep = np.isfinite(values[station_ix])
    if leave_one_out:
        # In validation the target array is the station array in the same order.
        keep &= target_ix != station_ix
    target_ix, station_ix = target_ix[keep], station_ix[keep]
    dist = shapely.distance(shapely.centroid(targets[target_ix]), station_points[station_ix])
    pairs = pd.DataFrame({"target": target_ix, "dist": dist, "value": values[station_ix]})
    exact = pairs.loc[pairs["dist"].eq(0)].groupby("target")["value"].mean()
    positive = pairs.loc[pairs["dist"].gt(0)].copy()
    positive["weight"] = positive["dist"] ** (-power)
    positive["weighted_value"] = positive["weight"] * positive["value"]
    sums = positive.groupby("target")[["weighted_value", "weight"]].sum()
    out = np.full(len(targets), np.nan, dtype=float)
    out[sums.index.to_numpy(dtype=int)] = sums["weighted_value"] / sums["weight"]
    out[exact.index.to_numpy(dtype=int)] = exact
    return out


def attach_station_zonal_means(
    areas: pd.DataFrame,
    boundaries: gpd.GeoDataFrame,
    stations: pd.DataFrame,
    *,
    min_hours: int = MIN_STATION_HOURS,
    radius_m: float | dict[str, float] | None = None,
    power: float = IDW_POWER,
    target_columns: dict[str, str] | None = None,
) -> pd.DataFrame:
    """Assign each SA inverse-distance weighted (power 2) station means within radius.

    Default radii are 25 km for PM2.5 and 10 km for NO2 around each Small Area polygon;
    areas with no qualifying monitor within radius stay null. If a ``station_type``
    column is published and populated, NO2 uses only background/suburban stations;
    airquality.ie does not publish site type (only instrument model), so all
    qualifying NO2 stations within 10 km are included when ``station_type`` is absent.
    """
    out = areas.copy()
    sa = boundaries.loc[boundaries["sa_code"].isin(out["sa_code"])].to_crs(2157)
    sa_geom = shapely.make_valid(sa.geometry.to_numpy())

    if radius_m is None:
        radii = STATION_RADII_M
    elif isinstance(radius_m, dict):
        radii = {pol: float(radius_m.get(pol, STATION_RADII_M[pol])) for pol in ("pm25", "no2")}
    else:
        radii = {"pm25": float(radius_m), "no2": float(radius_m)}

    for pol in ("pm25", "no2"):
        col = f"{pol}_ugm3"
        dest_col = (target_columns or {}).get(pol, col)
        valid = _eligible_stations(stations, pol, min_hours)
        interpolated = _station_idw(
            sa_geom, _station_points(valid), valid[col].to_numpy(dtype=float), radii[pol], power
        )
        out[dest_col] = out["sa_code"].map(pd.Series(interpolated, index=sa["sa_code"]))
    return out


def sample_raster_at_points(points: pd.DataFrame, raster_path: Path) -> pd.Series:
    """Sample numeric concentration raster (band 1) at WGS84 (lon, lat) point coordinates."""
    if points.empty:
        return pd.Series(dtype=float, index=points.index)
    validate_concentration_raster(raster_path)
    out = np.full(len(points), np.nan, dtype=float)
    lon = pd.to_numeric(points["lon"], errors="coerce").to_numpy(dtype=float)
    lat = pd.to_numeric(points["lat"], errors="coerce").to_numpy(dtype=float)
    finite_mask = np.isfinite(lon) & np.isfinite(lat)
    if not finite_mask.any():
        return pd.Series(out, index=points.index, dtype=float)
    with rasterio.open(raster_path) as src:
        tr = Transformer.from_crs(4326, src.crs, always_xy=True)
        xs, ys = tr.transform(lon[finite_mask], lat[finite_mask])
        left, bottom, right, top = src.bounds
        in_bounds = (xs >= left) & (xs < right) & (ys > bottom) & (ys <= top)
        coords = zip(xs[in_bounds], ys[in_bounds], strict=True)
        for index, val in zip(np.flatnonzero(finite_mask)[in_bounds], src.sample(coords, indexes=1, masked=True), strict=True):
            value = np.ma.asarray(val, dtype=float).filled(np.nan)[0]
            if np.isfinite(value) and value >= 0:
                out[index] = value
    return pd.Series(out, index=points.index, dtype=float)


def station_residual_corrections(
    boundaries: gpd.GeoDataFrame, stations: pd.DataFrame, raster_path: Path, pollutant: str,
) -> pd.Series:
    """Interpolate station-minus-grid residuals around Small Area centroids."""
    valid = _eligible_stations(stations, pollutant, MIN_STATION_HOURS)
    residuals = valid[f"{pollutant}_ugm3"] - sample_raster_at_points(valid, raster_path)
    centroids = shapely.centroid(shapely.make_valid(boundaries.to_crs(2157).geometry.to_numpy()))
    corrections = _station_idw(
        centroids, _station_points(valid), residuals.to_numpy(), STATION_RADII_M[pollutant]
    )
    return pd.Series(corrections, index=boundaries.index)


def validate_station_loo(stations: pd.DataFrame, grid_paths: dict[str, Path]) -> pd.DataFrame:
    """Score held-out predictions on common stations and on all available pairs."""
    rows = []
    for pollutant, path in grid_paths.items():
        valid = _eligible_stations(stations, pollutant, MIN_STATION_HOURS)
        observed = valid[f"{pollutant}_ugm3"].to_numpy(dtype=float)
        grid = sample_raster_at_points(valid, path).to_numpy()
        points = _station_points(valid)
        radius = STATION_RADII_M[pollutant]
        station_idw = _station_idw(points, points, observed, radius, leave_one_out=True)
        correction = _station_idw(points, points, observed - grid, radius, leave_one_out=True)
        predictions = {
            "grid": grid,
            "station_idw": station_idw,
            "grid_plus_residual_idw": grid + np.nan_to_num(correction),
        }
        common = np.isfinite(grid) & np.isfinite(station_idw)
        for method, prediction in predictions.items():
            for cohort, keep in (("common", common), ("available", np.isfinite(prediction))):
                pred, obs = prediction[keep], observed[keep]
                errors = pred - obs
                rows.append({
                    "pollutant": pollutant,
                    "method": method,
                    "cohort": cohort,
                    "n": len(errors),
                    "r": np.corrcoef(pred, obs)[0, 1] if np.unique(pred).size > 1
                    and np.unique(obs).size > 1 else np.nan,
                    "rmse": np.sqrt(np.mean(errors**2)) if len(errors) else np.nan,
                    "bias": errors.mean() if len(errors) else np.nan,
                })
    return pd.DataFrame(rows)


def crosscheck_grid_and_stations(
    areas: pd.DataFrame,
    stations: pd.DataFrame,
    grid_paths: dict[str, Path],
) -> dict[str, dict[str, dict[str, float | int | None]]]:
    """Compare gridded EEA-HE RIMM against EPA stations at station points and Small Areas."""
    report: dict[str, dict[str, dict[str, float | int | None]]] = {
        "station_locations": {},
        "small_areas": {},
    }
    for pol in ("pm25", "no2"):
        col = f"{pol}_ugm3"
        hcol = f"{pol}_hours"
        valid_st = stations[
            stations[hcol].ge(MIN_STATION_HOURS)
            & np.isfinite(stations[col])
            & stations[col].ge(0)
        ].copy()
        if pol in grid_paths and not valid_st.empty:
            grid_at_st = sample_raster_at_points(valid_st, grid_paths[pol])
            pair_st = pd.DataFrame({"station": valid_st[col], "grid": grid_at_st}).dropna()
            corr_st = calculate_correlation(pair_st["station"], pair_st["grid"])
            report["station_locations"][pol] = {
                "n": corr_st.n,
                "r": corr_st.r if corr_st.n >= 3 and np.isfinite(corr_st.r) else None,
                "p_value": corr_st.p_value if corr_st.n >= 3 and np.isfinite(corr_st.p_value) else None,
                "mean_station": float(pair_st["station"].mean()) if len(pair_st) else None,
                "mean_grid": float(pair_st["grid"].mean()) if len(pair_st) else None,
            }
        idw_col = f"{pol}_station_idw_ugm3"
        if col in areas.columns and idw_col in areas.columns:
            pair_sa = areas[[col, idw_col]].dropna()
            corr_sa = calculate_correlation(pair_sa[idw_col], pair_sa[col])
            report["small_areas"][pol] = {
                "n": corr_sa.n,
                "r": corr_sa.r if corr_sa.n >= 3 and np.isfinite(corr_sa.r) else None,
                "p_value": corr_sa.p_value if corr_sa.n >= 3 and np.isfinite(corr_sa.p_value) else None,
                "mean_station_idw": float(pair_sa[idw_col].mean()) if len(pair_sa) else None,
                "mean_grid": float(pair_sa[col].mean()) if len(pair_sa) else None,
            }
    return report


def download_air_quality(raw_dir: Path) -> dict[str, Path]:
    """Try EEA-HE RIMM 1 km COGs, then legacy EEA/EPA GeoTIFFs, then airquality.ie stations."""
    from aequitas.ireland.download import verified_ie1_file

    raw_ie = raw_dir / "ireland"
    raw_ie.mkdir(parents=True, exist_ok=True)
    grid = download_eea_rimm(raw_dir)
    if grid is None:
        grid = _try_download_geotiffs(raw_ie, "eea", EEA_INTERPOLATED_URLS)
    if grid is None:
        grid = _try_download_geotiffs(raw_ie, "epa", EPA_GEOTIFF_URLS)
    station_dest = raw_ie / f"airquality_ie_{AIR_QUALITY_YEAR}_stations.csv"
    paths = grid or {}
    try:
        stations = verified_ie1_file(station_dest) if grid else None
        paths["stations"] = stations or download_airquality_ie_stations(station_dest)
    except Exception as exc:  # noqa: BLE001
        logger.warning("airquality.ie station refresh failed: {}", exc)
    return paths
