"""2022 PM2.5 and NO2 concentrations in ug/m3 for Ireland Small Areas.

Source priority:
1. EEA 1 km annual PM2.5 / NO2 interpolated GeoTIFF grids (sdi.eea.europa.eu; may be 503).
2. EPA Ireland gridded GeoTIFFs if published.
3. EPA Ireland / airquality.ie 2022 annual mean station measurements (ug/m3).
"""

from __future__ import annotations

import io
import re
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
from rasterio.windows import Window
from rasterio.windows import from_bounds as window_from_bounds

from aequitas.ingestion.download import _sha256, _stream_to, _write_meta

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
        arr = src.read(1, window=sample_win).astype(float)
        if src.nodata is not None:
            arr = np.where(arr == float(src.nodata), np.nan, arr)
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
        arr = src.read(1, window=win).astype(float)
        if src.nodata is not None:
            arr = np.where(arr == float(src.nodata), np.nan, arr)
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


def _extract_geotiff_from_download(downloaded: Path, target: Path, pollutant: str) -> bool:
    if zipfile.is_zipfile(downloaded):
        with zipfile.ZipFile(downloaded) as zf:
            tifs = [n for n in zf.namelist() if n.lower().endswith((".tif", ".tiff"))]
            if not tifs:
                return False
            token = "pm25" if pollutant == "pm25" else "no2"
            preferred = [n for n in tifs if token in n.lower().replace(".", "").replace("_", "")]
            chosen = preferred[0] if preferred else (tifs[0] if len(tifs) == 1 else "")
            if not chosen:
                return False
            target.write_bytes(zf.read(chosen))
    else:
        head = downloaded.read_bytes()[:4]
        if head not in (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"):
            return False
        downloaded.replace(target)
    validate_concentration_raster(target)
    return True


def _try_download_geotiffs(
    raw_ie: Path, prefix: str, urls_by_pollutant: dict[str, tuple[str, ...]]
) -> dict[str, Path] | None:
    resolved: dict[str, Path] = {}
    with TemporaryDirectory(dir=raw_ie) as stage:
        stage_dir = Path(stage)
        for pollutant, urls in urls_by_pollutant.items():
            dest = raw_ie / f"{prefix}_{pollutant}_{AIR_QUALITY_YEAR}.tif"
            for url in urls:
                tmp_dl = stage_dir / f"{prefix}_{pollutant}.download"
                tmp_tif = stage_dir / dest.name
                try:
                    _stream_to(url, tmp_dl, retries=1)
                    if not _extract_geotiff_from_download(tmp_dl, tmp_tif, pollutant):
                        raise ValueError(f"Response from {url} is not a valid {pollutant} GeoTIFF")
                    digest = _sha256(tmp_tif)
                    tmp_tif.replace(dest)
                    meta = _write_meta(dest, url, {}, None)
                    if meta["sha256"] != digest:
                        raise ValueError(f"SHA-256 changed after writing {dest.name}")
                    resolved[pollutant] = dest
                    break
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Grid air quality fetch failed ({} / {}): {}", pollutant, url, exc)
            if pollutant not in resolved:
                return None
    return resolved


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


def attach_station_zonal_means(
    areas: pd.DataFrame,
    boundaries: gpd.GeoDataFrame,
    stations: pd.DataFrame,
    *,
    min_hours: int = MIN_STATION_HOURS,
    radius_m: float | dict[str, float] | None = None,
    power: float = IDW_POWER,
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
    sa_codes = sa["sa_code"].to_numpy()
    sa_geom = shapely.make_valid(sa.geometry.to_numpy())
    sa_centroids = shapely.centroid(sa_geom)
    tr = Transformer.from_crs(4326, 2157, always_xy=True)

    if radius_m is None:
        radii = STATION_RADII_M
    elif isinstance(radius_m, dict):
        radii = {pol: float(radius_m.get(pol, STATION_RADII_M[pol])) for pol in ("pm25", "no2")}
    else:
        radii = {"pm25": float(radius_m), "no2": float(radius_m)}

    for pol in ("pm25", "no2"):
        col = f"{pol}_ugm3"
        hcol = f"{pol}_hours"
        valid = stations[stations[hcol].ge(min_hours) & np.isfinite(stations[col]) & stations[col].ge(0)]
        if pol == "no2" and "station_type" in valid.columns and valid["station_type"].notna().any():
            stype = valid["station_type"].astype("string").str.lower()
            valid = valid[stype.str.contains("background|suburban", na=False)]
        if valid.empty or sa.empty:
            out[col] = np.nan
            continue
        sx, sy = tr.transform(valid["lon"].to_numpy(dtype=float), valid["lat"].to_numpy(dtype=float))
        pts = shapely.points(sx, sy)
        sa_ix, st_ix = shapely.STRtree(pts).query(
            sa_geom, predicate="dwithin", distance=radii[pol]
        )
        if len(sa_ix) == 0:
            out[col] = np.nan
            continue
        dist = shapely.distance(sa_centroids[sa_ix], pts[st_ix])
        vals = valid[col].to_numpy(dtype=float)[st_ix]
        pairs = pd.DataFrame({"sa_ix": sa_ix, "dist": dist, "val": vals})
        exact = pairs.loc[pairs["dist"] == 0].groupby("sa_ix")["val"].mean()
        positive = pairs.loc[pairs["dist"] > 0].copy()
        if not positive.empty:
            positive["w"] = positive["dist"] ** (-power)
            positive["wv"] = positive["w"] * positive["val"]
            agg = positive.groupby("sa_ix")[["wv", "w"]].sum()
            idw = agg["wv"] / agg["w"].where(agg["w"] > 0)
        else:
            idw = pd.Series(dtype=float)
        combined = idw.reindex(idw.index.union(exact.index))
        combined.update(exact)
        mapped = pd.Series(
            combined.to_numpy(dtype=float), index=sa_codes[combined.index.to_numpy(dtype=int)]
        )
        out[col] = out["sa_code"].map(mapped)
    return out


def download_air_quality(raw_dir: Path) -> dict[str, Path]:
    """Try EEA 1 km interpolated grid, then EPA GeoTIFF, then EPA airquality.ie stations."""
    raw_ie = raw_dir / "ireland"
    raw_ie.mkdir(parents=True, exist_ok=True)
    for prefix, urls in (("eea", EEA_INTERPOLATED_URLS), ("epa", EPA_GEOTIFF_URLS)):
        grid = _try_download_geotiffs(raw_ie, prefix, urls)
        if grid is not None:
            return grid
    station_dest = raw_ie / f"airquality_ie_{AIR_QUALITY_YEAR}_stations.csv"
    try:
        return {"stations": download_airquality_ie_stations(station_dest)}
    except Exception as exc:  # noqa: BLE001
        logger.warning("airquality.ie station refresh failed: {}", exc)
        return {}
