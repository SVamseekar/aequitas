import json
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import rasterio
import requests
from shapely.geometry import box

from aequitas.france import environment_download as D
from aequitas.france.environment import load_pm25_by_iris, read_ineris_pm25


def _factors(value: float = 0.15) -> dict[str, Any]:
    return {
        "total": len(D.ADEME_FACTORS),
        "results": [
            {
                D.ADEME_ID: identifier,
                "Unité_français": unit,
                "Type_Ligne": "Elément",
                "Type_de_l'élément": "Facteur d'émission",
                "Statut_de_l'élément": "Valide générique",
                "Total_poste_non_décomposé": value,
                "Date_de_modification": "2025-04-24",
                "Nom_base_français": f"Renamed {identifier}",
                "Nom_attribut_français": "Variant",
            }
            for identifier, unit in D.ADEME_FACTORS.items()
        ],
    }


def _response(url: str, status: int = 200, data: bytes = b"") -> requests.Response:
    response = requests.Response()
    response.status_code, response.url = status, url
    response._content = data
    response._content_consumed = True
    return response


def test_ademe_refreshes_and_preserves_prior_validated_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = requests.Session()
    payloads = iter([_factors(), _factors(0.22), _factors(float("nan"))])
    calls = []

    def get(url: str, *, params: dict[str, str | int], timeout: int) -> requests.Response:
        assert url == D.ADEME_API and params == D.ADEME_QUERY
        calls.append(url)
        return _response(f"{url}?{urlencode(params)}", data=json.dumps(next(payloads)).encode())

    monkeypatch.setattr(session, "get", get)
    first = D.download_ademe(tmp_path, session)
    second = D.download_ademe(tmp_path, session)
    with pytest.raises(ValueError, match="Invalid ADEME emission total"):
        D.download_ademe(tmp_path, session)
    path, snapshot = D.load_snapshot(tmp_path, "ademe")
    assert snapshot == second
    assert first["sha256"] != second["sha256"] and path.with_name(first["file"]).exists()
    assert D.parse_ademe(path.read_bytes())[D.ADEME_BUS_ID]["kg_co2e"] == 0.22
    label = f"Renamed {D.ADEME_BUS_ID} — Variant"
    assert D.parse_ademe(path.read_bytes())[D.ADEME_BUS_ID]["label"] == label
    assert snapshot["factor_labels"][D.ADEME_BUS_ID] == label
    assert len(calls) == 3
    path.write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="SHA-256"):
        D.load_snapshot(tmp_path, "ademe")


@pytest.mark.parametrize("change", ["wrong_unit", "duplicate", "missing", "archived"])
def test_ademe_rejects_bad_rows(change: str) -> None:
    payload = _factors()
    rows = payload["results"]
    if change == "wrong_unit":
        rows[0]["Unité_français"] = "kgCO2e/km"
    elif change == "duplicate":
        rows[-1] = rows[0]
    elif change == "missing":
        rows.pop()
    else:
        rows[0]["Statut_de_l'élément"] = "Archivé"
    with pytest.raises(ValueError):
        D.parse_ademe(json.dumps(payload).encode())


def test_pm25_fallback_after_three_503_or_504(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    csv = (
        b"date_mesure,geocode_commune,polluant,valeur\n"
        b"2023-01-01,01007,PM2.5,99\n"
        b"2024-01-01,01007,PM2.5,7.5\n"
    )
    ineris_url = f"https://static.data.gouv.fr/test/{D.INERIS_FILENAME}"
    responses = iter(
        [
            _response(D.EEA_DOWNLOAD, 503),
            _response(D.EEA_DOWNLOAD, 504),
            _response(D.EEA_DOWNLOAD, 503),
            _response(
                D.INERIS_API,
                data=json.dumps({"resources": [{"url": ineris_url, "format": "csv"}]}).encode(),
            ),
            _response(ineris_url, data=csv),
        ]
    )

    def get(url: str, **kwargs: object) -> requests.Response:
        response = next(responses)
        assert url == response.url
        return response

    session = requests.Session()
    monkeypatch.setattr(session, "get", get)
    monkeypatch.setattr(D.time, "sleep", lambda _: None)
    _archive_test_cog(tmp_path)
    source = D.download_pm25(tmp_path, session)
    path, stored = D.load_snapshot(tmp_path, "pm25")
    assert stored == source and path.read_bytes() == csv
    assert source["resolution"] == "commune" and "503, 504, 503" in source["fallback_reason"]
    mapped = load_pm25_by_iris(
        path, source, pd.Series(["010070000", "010100000"]), tmp_path / "unused"
    )
    assert mapped["pm25_ug_m3"].iloc[0] == 7.5 and pd.isna(mapped["pm25_ug_m3"].iloc[1])


COG_CSV = (
    "MOD,DATE_EFF,TYPECOM_AV,COM_AV,TYPECOM_AP,COM_AP\n"
    "32,2024-01-01,COM,01001,COM,01002\n"
    "32,2024-01-01,COM,01001,COMD,01001\n"
    "32,2024-01-01,COM,01002,COM,01002\n"
    "21,2024-01-01,COM,01003,COM,01003\n"
    "21,2024-01-01,COM,01003,COM,01004\n"
    "41,2023-06-01,COM,01005,COM,01006\n"
    "32,2023-01-01,COM,01007,COM,01002\n"
    "32,2025-01-01,COM,01008,COM,01002\n"
    "32,2024-01-01,COM,01009,COM,01011\n"
)


def _archive_test_cog(raw: Path) -> None:
    csv = raw / "cog.csv"
    csv.write_text(COG_CSV)
    D.archive_cog(raw, csv, D.COG_DOWNLOAD)


def test_ineris_cog_maps_whole_mergers_and_masks_changed_boundaries(tmp_path: Path) -> None:
    cog = tmp_path / "cog.csv"
    cog.write_text(
        COG_CSV.replace("COM,01008,COM,01002", "COM,01008,COM,01010")
        + "21,2024-01-01,COM,60054,COM,60054\n"
        + "21,2024-01-01,COM,60054,COM,60694\n"
        + "32,2025-01-01,COM,01002,COM,01010\n"
        + "21,2025-01-01,COM,01003,COM,01003\n"
        + "21,2025-01-01,COM,01003,COM,01004\n"
        + "32,2026-01-01,COM,01010,COM,01011\n"
    )
    D.archive_cog(tmp_path, cog, D.COG_DOWNLOAD)
    csv = tmp_path / "pm25.csv"
    values = {"01002": 2, "01003": 3, "01004": 4, "01005": 5, "01009": 9,
              "01010": 10, "01011": 11, "60054": 7.5}
    csv.write_text("date_mesure,geocode_commune,polluant,valeur\n" + "".join(
        f"2024-01-01,{code},PM2.5,{value}\n" for code, value in values.items()
    ))
    D.archive_pm25(tmp_path, csv, "https://example.test", fallback_reason="EEA unavailable")
    path, source = D.load_snapshot(tmp_path, "pm25")
    iris = pd.Series(["600540000", "010050000", "010020000", "010080000",
                      "010100000", "010030000", "010040000", "010090000"])
    mapped = load_pm25_by_iris(path, source, iris, tmp_path / "unused")
    assert mapped["pm25_ug_m3"].dropna().to_dict() == {
        0: 7.5, 1: 5, 2: 10, 3: 10, 4: 10, 7: 9,
    }
    assert mapped["pm25_commune_code"].iloc[2:5].tolist() == ["01010"] * 3
    assert mapped["pm25_cog_unmatched"].sum() == 2


def test_cog_refresh_validates_schema_and_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payloads = iter([COG_CSV.encode(), COG_CSV.replace("01008", "01010").encode(), b"<html>"])
    session = requests.Session()

    def get(url: str, **kwargs: object) -> requests.Response:
        assert url == D.COG_DOWNLOAD
        return _response(url, data=next(payloads))

    monkeypatch.setattr(session, "get", get)
    first = D.download_cog(tmp_path, session)
    second = D.download_cog(tmp_path, session)
    assert second["sha256"] != first["sha256"]
    with pytest.raises(ValueError):
        D.download_cog(tmp_path, session)
    path, manifest = D.load_snapshot(tmp_path, D.COG_DATASET)
    assert manifest == second
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="SHA-256"):
        D.load_snapshot(tmp_path, D.COG_DATASET)


def test_ineris_without_cog_does_not_join_old_codes_directly(tmp_path: Path) -> None:
    path = tmp_path / "france" / "pm25" / "snapshot.csv"
    source = {"resolution": "commune"}
    mapped = load_pm25_by_iris(
        path, source, pd.Series(["010010000"]), tmp_path / "unused"
    )
    assert mapped["pm25_ug_m3"].isna().all()
    assert source["cog_unavailable"]


def test_eea_preferred_and_masks_nodata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    from zipfile import ZipFile

    tiff = tmp_path / "synthetic.tif"
    transform = rasterio.transform.from_origin(3_000_000, 3_000_000, 1000, 1000)
    with rasterio.open(
        tiff,
        "w",
        driver="GTiff",
        height=1,
        width=2,
        count=1,
        dtype="float32",
        crs="EPSG:3035",
        transform=transform,
        nodata=-9999,
    ) as dataset:
        dataset.write(np.array([[12, -9999]], dtype="float32"), 1)
    archive = io.BytesIO()
    with ZipFile(archive, "w") as zipped:
        zipped.write(tiff, "annual_mean.tif")
        zipped.write(tiff, "annual_mean_rmse.tif")
    session = requests.Session()

    def get(url: str, **kwargs: object) -> requests.Response:
        assert url == D.EEA_DOWNLOAD
        return _response(url, data=archive.getvalue())

    monkeypatch.setattr(session, "get", get)
    source = D.download_pm25(tmp_path, session)
    path, _ = D.load_snapshot(tmp_path, "pm25")
    assert source["resolution"] == "1 km grid" and source["year"] == D.EEA_YEAR
    codes = pd.Series(["010010000", "010020000"])
    shapes = tmp_path / "shapes.parquet"
    gpd.GeoDataFrame(
        {"iris_code": codes},
        geometry=[
            box(3_000_000, 2_999_000, 3_001_000, 3_000_000),
            box(3_001_000, 2_999_000, 3_002_000, 3_000_000),
        ],
        crs="EPSG:3035",
    ).to_parquet(shapes)
    mapped = load_pm25_by_iris(path, source, codes, shapes)
    assert mapped["pm25_ug_m3"].iloc[0] == 12 and pd.isna(mapped["pm25_ug_m3"].iloc[1])
    assert mapped["pm25_coverage"].tolist() == [1.0, 0.0]


def test_broken_eea_payload_does_not_trigger_ineris_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = requests.Session()

    def get(url: str, **kwargs: object) -> requests.Response:
        assert url == D.EEA_DOWNLOAD
        return _response(url, data=b"<html>not a raster</html>")

    monkeypatch.setattr(session, "get", get)
    with pytest.raises(rasterio.errors.RasterioIOError):
        D.download_pm25(tmp_path, session)
    assert D.load_snapshot(tmp_path, "pm25") is None


@pytest.mark.parametrize("rows", ["01001,NaN-not-a-number", "01001,-1", "01001,3\n01001,4"])
def test_ineris_rejects_invalid_concentration_or_duplicate(tmp_path: Path, rows: str) -> None:
    path = tmp_path / "communes.csv"
    path.write_text(
        "date_mesure,geocode_commune,polluant,valeur\n"
        + "\n".join(
            f"2024-01-01,{code},PM2.5,{value}"
            for code, value in (row.split(",") for row in rows.splitlines())
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        read_ineris_pm25(path)


def test_pm25_pipeline_prefers_cog_matching_loaded_geography(tmp_path: Path) -> None:
    from aequitas.france.pipeline import _load_pm25_concentrations

    france = tmp_path / "france"
    france.mkdir()
    (france / "fr1_cog_movements_2025.csv").write_text(COG_CSV)
    (france / "fr1_cog_movements_2026.csv").write_text(
        COG_CSV.replace("COM,01008,COM,01002", "COM,01008,COM,01010")
    )
    _archive_test_cog(tmp_path)
    pointer = france / D.COG_DATASET / "latest.json"
    old = json.loads(pointer.read_text())
    pointer.write_text(json.dumps({**old, "year": 2024}))
    csv = tmp_path / "pm25.csv"
    csv.write_text("date_mesure,geocode_commune,polluant,valeur\n2024-01-01,01002,PM2.5,7\n")
    D.archive_pm25(tmp_path, csv, "https://example.test", fallback_reason="EEA unavailable")
    path, source = D.load_snapshot(tmp_path, "pm25")
    mapped = _load_pm25_concentrations(tmp_path, path, source, pd.Series(["010080000"]))
    assert mapped["pm25_ug_m3"].tolist() == [7]
    assert source["commune_crosswalk"]["year"] == 2025
