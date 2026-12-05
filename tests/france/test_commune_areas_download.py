import hashlib
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
import requests

from aequitas.france import environment_download as download


def _archive(area: str) -> bytes:
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("meta_base-cc-serie-historique-2021.CSV", "COD_VAR;LIB_VAR\n")
        archive.writestr(
            "base-cc-serie-historique-2021.CSV",
            f"CODGEO;LIBGEO;SUPERF\n01330;Ruffieu;{area}\n"
            "2A004;Ajaccio;82.03\n75101;Paris 1er Arrondissement;1.83\n",
        )
    return buffer.getvalue()


def test_commune_areas_refresh_and_retain_last_valid_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_payload, second_payload = _archive("14.03"), _archive("14.04")
    payloads = iter((first_payload, second_payload, _archive("NaN")))
    session = requests.Session()

    def get(url: str, *, stream: bool, timeout: tuple[int, int]) -> requests.Response:
        assert url == download.COMMUNE_AREAS_DOWNLOAD and stream
        response = requests.Response()
        response.status_code = 200
        response.url = url
        response._content = next(payloads)
        response._content_consumed = True
        return response

    monkeypatch.setattr(session, "get", get)
    dest = tmp_path / "france" / "fr1_commune_areas_2024.csv"

    first = download.download_commune_areas(tmp_path, session)
    assert dest.read_text() == "CODGEO,SUPERF\n01330,14.03\n2A004,82.03\n"
    second = download.download_commune_areas(tmp_path, session)
    with pytest.raises(ValueError, match="INSEE commune areas"):
        download.download_commune_areas(tmp_path, session)

    path, source = download.load_snapshot(tmp_path, "commune_areas")
    assert source == second
    assert path.read_bytes() == second_payload
    assert path.with_name(first["file"]).read_bytes() == first_payload
    assert path.name == f"{source['fetched_at'][:10]}-{source['sha256']}.zip"
    assert source["download_url"] == download.COMMUNE_AREAS_DOWNLOAD
    assert source["licence"] == "Licence Ouverte v2.0"
    assert source["year"] == 2024 and source["unit"] == "km²"
    assert source["csv_sha256"] == hashlib.sha256(dest.read_bytes()).hexdigest()
    assert dest.read_text() == "CODGEO,SUPERF\n01330,14.04\n2A004,82.03\n"


def test_commune_areas_interrupted_csv_replace_preserves_the_previous_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "areas.zip"
    path.write_bytes(_archive("14.03"))
    first = download.archive_commune_areas(tmp_path, path, download.COMMUNE_AREAS_DOWNLOAD)
    dest = tmp_path / "france" / download.COMMUNE_AREAS_FILENAME
    replace = Path.replace

    def fail_csv(source: Path, target: Path) -> Path:
        if target == dest:
            raise OSError("interrupted CSV replacement")
        return replace(source, target)

    path.write_bytes(_archive("14.04"))
    monkeypatch.setattr(Path, "replace", fail_csv)
    with pytest.raises(OSError, match="interrupted CSV replacement"):
        download.archive_commune_areas(tmp_path, path, download.COMMUNE_AREAS_DOWNLOAD)

    _, receipt = download.load_snapshot(tmp_path, "commune_areas")
    assert receipt == first
    assert hashlib.sha256(dest.read_bytes()).hexdigest() == first["csv_sha256"]
