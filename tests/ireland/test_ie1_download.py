import hashlib
from pathlib import Path

import pandas as pd
import pytest
from PIL import Image
from pyproj import Transformer

from aequitas.ingestion.download import _write_meta, read_meta
from aequitas.ireland.air_quality import (
    _BOUNDS,
    download_air_quality,
    sample_epa_bands,
    validate_epa_overlay,
)
from aequitas.ireland.download import (
    _refresh_validated,
    verified_ie1_file,
    verified_ie1_or_fallback,
)


def test_download_refreshes_twice_and_preserves_previous_valid_file(tmp_path, monkeypatch):
    dest = tmp_path / "sample.csv"
    responses = iter([b"schema\nfirst\n", b"schema\nsecond\n", b"<html>"])
    url = "https://publisher.invalid/file"

    def fetch(url_arg, target, **kwargs):
        assert url_arg == url
        target.write_bytes(next(responses))

    def validate(target):
        if list(pd.read_csv(target)) != ["schema"]:
            raise ValueError("schema changed")

    monkeypatch.setattr("aequitas.ireland.download._stream_to", fetch)
    assert _refresh_validated(dest, (url,), validate) == dest
    assert _refresh_validated(dest, (url,), validate) == dest
    assert dest.read_bytes() == b"schema\nsecond\n"
    assert read_meta(dest)["sha256"] == hashlib.sha256(dest.read_bytes()).hexdigest()
    with pytest.raises(RuntimeError, match="Could not refresh"):
        _refresh_validated(dest, (url,), validate)
    assert verified_ie1_file(dest) == dest
    dest.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="SHA-256"):
        verified_ie1_file(dest)


def test_verified_ie1_or_fallback_uses_fallback_on_bad_hash(tmp_path):
    ie1 = tmp_path / "saps_2022_ie1.csv"
    fallback = tmp_path / "saps_2022.csv"
    ie1.write_text("bad\n", encoding="utf-8")
    _write_meta(ie1, "https://publisher.invalid/saps.csv", {}, None)
    ie1.write_text("tampered\n", encoding="utf-8")

    with pytest.raises(ValueError, match="SHA-256"):
        verified_ie1_or_fallback(ie1, fallback)

    fallback.write_text("fallback\n", encoding="utf-8")
    assert verified_ie1_or_fallback(ie1, fallback) == fallback


def test_epa_overlay_samples_legend_classes_and_keeps_invalid_pixels_null(tmp_path):
    path = tmp_path / "overlay.png"
    image = Image.new("RGBA", (3, 1))
    image.putdata([(0, 112, 255, 255), (255, 0, 0, 255), (0, 112, 255, 0)])
    image.save(path)
    projection = Transformer.from_crs(4326, 3857, always_xy=True)
    xmin, ymin, xmax, ymax = projection.transform_bounds(*_BOUNDS)
    lon, lat = projection.transform(
        [xmin + (xmax - xmin) * t for t in (1 / 6, 0.5, 5 / 6, 2)],
        [(ymin + ymax) / 2] * 4,
        direction="INVERSE",
    )
    points = pd.DataFrame({"lon": lon, "lat": lat})
    pm25 = sample_epa_bands(points, path, "pm25")
    no2 = sample_epa_bands(points, path, "no2")
    assert pm25.iloc[0] == 1 and pm25.iloc[1:].isna().all()
    assert no2.iloc[:2].tolist() == [1, 7] and no2.iloc[2:].isna().all()


def test_validate_epa_overlay_pins_city_bands_against_shifted_png(tmp_path, monkeypatch):
    dummy = tmp_path / "epa_pm25_2022.png"
    dummy.write_bytes(b"png")

    class _FakeImg:
        width, height = 14_359, 15_999

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("aequitas.ireland.air_quality._open_overlay", lambda p: _FakeImg())
    # Shifted PNG has non-null bands at all 3 cities, but wrong band values -> must fail.
    monkeypatch.setattr(
        "aequitas.ireland.air_quality.sample_epa_bands",
        lambda pts, p, pol: pd.Series([1.0, 1.0, 1.0], index=pts.index),
    )
    with pytest.raises(ValueError, match="shifted"):
        validate_epa_overlay(dummy, "pm25")

    monkeypatch.setattr(
        "aequitas.ireland.air_quality.sample_epa_bands",
        lambda pts, p, pol: pd.Series([4.0, 5.0, 4.0], index=pts.index),
    )
    validate_epa_overlay(dummy, "pm25")


def test_download_air_quality_tries_eea_then_falls_back_to_epa_stations(tmp_path, monkeypatch):
    def fake_grid(raw_ie, prefix, urls):
        return None  # simulate EEA 503 and unavailable EPA GeoTIFF

    def fake_stations(dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("station_code,location,lat,lon,pm25_hours,pm25_ugm3,no2_hours,no2_ugm3,source_url\n")
        return dest

    monkeypatch.setattr("aequitas.ireland.air_quality._try_download_geotiffs", fake_grid)
    monkeypatch.setattr("aequitas.ireland.air_quality.download_airquality_ie_stations", fake_stations)
    got = download_air_quality(tmp_path)
    assert list(got) == ["stations"]
    assert got["stations"].name == "airquality_ie_2022_stations.csv"


def test_download_eea_rimm_extracts_only_2022_and_deletes_zips(tmp_path, monkeypatch):
    from zipfile import ZipFile

    import numpy as np
    import rasterio
    from rasterio.transform import from_origin

    from aequitas.ireland.air_quality import download_eea_rimm, find_eea_rimm_rasters

    def make_tif(path: Path, val: float) -> None:
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            height=2,
            width=2,
            count=1,
            dtype="float32",
            crs="EPSG:3035",
            transform=from_origin(3_200_000.0, 3_400_000.0, 1000, 1000),
            nodata=-9999.0,
        ) as dst:
            dst.write(np.full((2, 2), val, dtype="float32"), 1)

    def fake_stream(url, dest, **kwargs):
        dest.parent.mkdir(parents=True, exist_ok=True)
        pol = "pm2.5" if "pm2p5" in url else "no2"
        stage = tmp_path / f"build_{pol}"
        stage.mkdir(exist_ok=True)
        with ZipFile(dest, "w") as zf:
            uncertainty = stage / f"air_quality.pse_{pol}_1km_s_20220101_20221231_eu_epsg.3035_v20250306.tif"
            make_tif(uncertainty, 1.0)
            zf.write(uncertainty, arcname=uncertainty.name)
            for yr in (2021, 2022, 2023):
                tif = stage / f"{pol}_mean_annual_1km_s_{yr}0101_{yr}1231_eu_epsg.3035_v20250306.tif"
                make_tif(tif, 8.0 if pol == "pm2.5" else 14.0)
                zf.write(tif, arcname=tif.name)

    monkeypatch.setattr("aequitas.ireland.air_quality._stream_to", fake_stream)
    got = download_eea_rimm(tmp_path)
    assert set(got) == {"pm25", "no2"}
    rimm_dir = tmp_path / "eea_rimm"
    assert sorted(p.name for p in rimm_dir.iterdir()) == [
        "no2_mean_annual_1km_s_20220101_20221231_eu_epsg.3035_v20250306.tif",
        "no2_mean_annual_1km_s_20220101_20221231_eu_epsg.3035_v20250306.tif.meta.json",
        "pm2.5_mean_annual_1km_s_20220101_20221231_eu_epsg.3035_v20250306.tif",
        "pm2.5_mean_annual_1km_s_20220101_20221231_eu_epsg.3035_v20250306.tif.meta.json",
    ]
    assert find_eea_rimm_rasters(tmp_path) == got
    meta = read_meta(got["pm25"])
    assert meta and "19566932" in meta["url"] and meta["sha256"] and meta["fetched_at"]


def test_parse_airquality_html_filters_2022_and_counts_distinct_hours():
    from aequitas.ireland.air_quality import _parse_airquality_ie_html

    # 2 readings in the same 2022 hour -> 1 distinct hour (mean 10.0), plus 1 reading in another 2022 hour (20.0).
    # Non-2022 readings (2021, 2024) must be excluded completely.
    html = """
    type: 'line', name: 'PM2.5',
    data: [
      [Date.UTC(2021,11,31,23,0,0), 999.0],
      [Date.UTC(2022,0,1,0,0,0), 8.0],
      [Date.UTC(2022,0,1,0,15,0), 12.0],
      [Date.UTC(2022,0,1,1,0,0), 20.0],
      [Date.UTC(2024,0,1,0,0,0), 888.0]
    ] //endforeach
    type: 'line', name: 'NO2',
    data: [
      [Date.UTC(2024,5,1,12,0,0), 50.0]
    ] //endforeach
    """
    parsed = _parse_airquality_ie_html(html)
    assert parsed["pm25"] == (2, 15.0)
    assert "no2" not in parsed


def test_download_airquality_stations_fails_on_failed_epa_fetch(tmp_path, monkeypatch):
    import requests

    from aequitas.ireland.air_quality import download_airquality_ie_stations, validate_airquality_stations

    monitors = [
        {"code": "EPA-1", "location": "Site 1", "latitude": "53.35", "longitude": "-6.26"},
        {"code": "EPA-2", "location": "Site 2", "latitude": "51.90", "longitude": "-8.47"},
    ]

    class _Resp:
        def __init__(self, status_code, json_data=None, text=""):
            self.status_code = status_code
            self._json = json_data
            self.text = text

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(f"HTTP {self.status_code}")

        def json(self):
            return self._json

    def fake_get(url, **kwargs):
        if "get-monitors.php" in url:
            return _Resp(200, json_data=monitors)
        if "station=EPA-1" in url:
            return _Resp(200, text="Highcharts type: 'line' name: 'PM2.5' data: [[Date.UTC(2022,0,1,0,0,0), 8.0]]")
        return _Resp(503, text="Service Unavailable")

    monkeypatch.setattr("aequitas.ireland.air_quality.requests.get", fake_get)
    monkeypatch.setattr("aequitas.ireland.air_quality.time.sleep", lambda _: None)
    with pytest.raises(RuntimeError, match="EPA-2"):
        download_airquality_ie_stations(tmp_path / "stations.csv")

    csv_path = tmp_path / "partial.csv"
    pd.DataFrame(
        [
            {
                "station_code": f"EPA-{i}",
                "location": f"Loc {i}",
                "lat": 53.3,
                "lon": -6.2,
                "pm25_hours": 5000,
                "pm25_ugm3": 8.0,
                "no2_hours": 5000,
                "no2_ugm3": 15.0,
                "source_url": "https://airquality.ie",
            }
            for i in range(15)
        ]
    ).to_csv(csv_path, index=False)
    with pytest.raises(ValueError, match="Missing 1 EPA station"):
        validate_airquality_stations(csv_path, expected_codes={f"EPA-{i}" for i in range(16)})
