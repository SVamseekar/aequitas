"""France destination points and the raw FR-3 source manifest.

Destinations (metropolitan France only, WGS84):
- gp: BPE D265 general practitioners (BPE locates RPPS-registered doctors).
- school: BPE C107-C109 primary, C201 collège, C301-C303 lycées.
- hospital: BPE D101 short-stay hospital establishments (FINESS-derived).
- supermarket: BPE B104 hypermarkets and B105 supermarkets.
- jobs: one point per IRIS with active employer establishments in Sirene, at the
  mean establishment location. Weight = establishment count, not employees.
"""

import argparse
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.request import Request, urlopen

import pandas as pd
import pyarrow.parquet as pq

from aequitas.analytics.destinations import DEST_TYPES as SHARED_TYPES
from aequitas.analytics.destinations import write_destination_frame
from aequitas.core.datastore import data_dir
from aequitas.core.timing import StageTimer, run_timings
from aequitas.france.constants import FR_BBOX

OPEN_LICENCE = "Licence Ouverte 2.0"
STATIC = "https://static.data.gouv.fr/resources/"
SIRENE_GEO = "geolocalisation-des-etablissements-du-repertoire-sirene-pour-les-etudes-statistiques/"
SIRENE_STOCK = "base-sirene-des-entreprises-et-de-leurs-etablissements-siren-siret/"
GEOFABRIK = "https://download.geofabrik.de/europe/france-latest.osm.pbf"
# name: (url, licence, vintage)
SOURCES = {
    "destinations/BPE25.parquet": (
        "https://www.insee.fr/fr/statistiques/fichier/8217525/BPE25.parquet",
        OPEN_LICENCE,
        "BPE 2025 edition",
    ),
    "destinations/sirene_geo.parquet": (
        STATIC + SIRENE_GEO + "20261123-064215/"
        "geoloc-geolocalisationetablissement-sirene-pour-etudes-statistiques-parquet.parquet",
        OPEN_LICENCE,
        "Sirene geolocation snapshot 2026-11-23",
    ),
    "destinations/sirene_stock.parquet": (
        STATIC + SIRENE_STOCK + "20261201-075748/stock-stocketablissement-parquet.parquet",
        OPEN_LICENCE,
        "Sirene StockEtablissement 2026-12-01",
    ),
    "france-latest.osm.pbf": (GEOFABRIK, "ODbL 1.0", "Geofabrik daily extract"),
}
BPE_CODES = {
    "gp": ["D265"],
    "school": ["C107", "C108", "C109", "C201", "C301", "C302", "C303"],
    "hospital": ["D101"],  # acute hospitals, one BPE equipment per site
    "supermarket": ["B104", "B105"],  # hypermarkets and supermarkets
}
DEST_TYPES = ("jobs", *BPE_CODES)


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def atomic_parquet(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / path.name
        frame.to_parquet(staged, index=False)
        staged.replace(path)


def atomic_json(value: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / path.name
        staged.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        staged.replace(path)


def check_raw(path: Path) -> dict:
    """Reject truncated files. Parquet needs a footer; a PBF needs its header and md5 sidecar."""
    if path.suffix == ".parquet":
        meta = pq.ParquetFile(path).metadata
        return {"rows": meta.num_rows}
    with path.open("rb") as stream:
        if b"OSMHeader" not in stream.read(128):
            raise ValueError(f"Missing OSM PBF header in {path.name}")
    sidecar = path.with_name(path.name + ".md5")
    if not sidecar.is_file():
        raise ValueError(f"Missing Geofabrik checksum for {path.name}")
    expected = sidecar.read_text().split()
    if not expected or not re.fullmatch(r"[0-9a-fA-F]{32}", expected[0]):
        raise ValueError(f"Invalid Geofabrik checksum for {path.name}")
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "md5").hexdigest()
    if actual != expected[0].lower():
        raise ValueError(f"{path.name} md5 {actual} != published {expected[0]}")
    extra = {"md5_verified": actual}
    try:
        import osmium
    except ImportError:
        return extra
    with osmium.io.Reader(str(path), osmium.osm.osm_entity_bits.NOTHING) as reader:
        extra["osm_replication_timestamp"] = reader.header().get(
            "osmosis_replication_timestamp", ""
        )
    return extra


def _download(url: str, path: Path, staged: Path) -> None:
    """Reuse the predecessor's prefix on immutable Sirene URLs and checksum-verified PBFs."""
    prefix = path.with_name(path.name + ".part")
    offset = prefix.stat().st_size if prefix.exists() else 0
    headers = {"Range": f"bytes={offset}-"} if offset else {}
    with urlopen(Request(url, headers=headers), timeout=90) as stream, staged.open("wb") as target:
        if stream.status == 206:
            content_range = re.fullmatch(
                r"bytes (\d+)-(\d+)/(\d+)", stream.headers.get("Content-Range", "")
            )
            if content_range is None:
                raise ValueError(f"Invalid range response for {path.name}")
            first, last, total = map(int, content_range.groups())
            if first != offset or last + 1 != total:
                raise ValueError(f"Unexpected range for {path.name}")
            if offset:
                with prefix.open("rb") as cached:
                    copyfileobj(cached, target, 1024 * 1024)
        else:
            size = stream.headers.get("Content-Length")
            total = int(size) if size else None
        copyfileobj(stream, target, 1024 * 1024)
        if total is not None and target.tell() != total:
            raise OSError(f"Incomplete download of {path.name}")


def fetch_sources(raw: Path, download: bool) -> dict:
    records = {}
    for name, (url, licence, vintage) in SOURCES.items():
        path = raw / name
        row = records[name] = {"url": url, "licence": licence, "vintage": vintage, "sha256": None}
        sidecar = path.with_name(path.name + ".md5")
        if download and (not path.exists() or (path.suffix == ".pbf" and not sidecar.exists())):
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with TemporaryDirectory(dir=path.parent) as temp:
                    staged = Path(temp) / path.name
                    if path.exists():
                        staged.hardlink_to(path)
                    else:
                        _download(url, path, staged)
                    if path.suffix == ".pbf":
                        staged_md5 = Path(temp) / sidecar.name
                        if sidecar.is_file():
                            staged_md5.hardlink_to(sidecar)
                        else:
                            with urlopen(url + ".md5", timeout=90) as stream:
                                staged_md5.write_bytes(stream.read(256))
                    check_raw(staged)
                    # Cache is append-only. Concurrent downloads cannot replace raw bytes.
                    if path.suffix == ".pbf" and not sidecar.exists():
                        sidecar.hardlink_to(staged_md5)
                    if not path.exists():
                        path.hardlink_to(staged)
            except (OSError, ValueError, URLError) as exc:
                row["error"] = str(exc)
        if path.is_file():
            try:
                row.update(check_raw(path))
            except (OSError, ValueError) as exc:
                row["error"] = f"invalid local file: {exc}"
                continue
            retrieved = datetime.fromtimestamp(path.stat().st_mtime, UTC).date().isoformat()
            row.update(sha256=sha256(path), bytes=path.stat().st_size, retrieved=retrieved)
    cached = raw / "destinations/bpe24.parquet"
    if cached.is_file():
        records["destinations/bpe24.parquet"] = {
            "url": "https://www.insee.fr/fr/statistiques/8217525",
            "licence": OPEN_LICENCE,
            "vintage": 2024,
            "origin": "existing local cache",
            "sha256": sha256(cached),
            "bytes": cached.stat().st_size,
        }
    atomic_json(records, raw / "fr3_sources.json")
    return records


def metropolitan(frame: pd.DataFrame) -> pd.Series:
    west, south, east, north = FR_BBOX
    return frame.lon.between(west, east) & frame.lat.between(south, north)


def bpe_points(path: Path) -> dict[str, pd.DataFrame]:
    """Use WGS84 equipment coordinates. Skip suppressed and overseas records."""
    cols = ["AN", "TYPEQU", "LATITUDE", "LONGITUDE", "NOMRS", "DCIRIS"]
    codes = {code: kind for kind, subset in BPE_CODES.items() for code in subset}
    frame = pd.read_parquet(path, columns=cols, filters=[("TYPEQU", "in", list(codes))])
    frame = frame.rename(
        columns={"LATITUDE": "lat", "LONGITUDE": "lon", "NOMRS": "name", "DCIRIS": "area_id"}
    )
    frame = frame.loc[metropolitan(frame)].reset_index(drop=True)
    if not set(frame.AN.astype(str)).issubset({"2024", "2025"}):
        raise ValueError("Unsupported BPE nomenclature vintage")
    frame["dest_type"] = frame.TYPEQU.map(codes)
    frame["source"] = "INSEE BPE " + frame.AN.astype(str)
    # Multiple practitioners may work at one address and SIRET is often redacted.
    frame["dest_id"] = "bpe-" + frame.AN.astype(str) + "-" + frame.index.astype(str)
    frame["weight"] = 1
    return {
        kind: frame.loc[frame.dest_type.eq(kind)].drop(columns=["AN", "TYPEQU"])
        for kind in BPE_CODES
    }


def job_points(stock: Path, geo: Path) -> pd.DataFrame:
    """One point per IRIS with active employer establishments, located at their mean position.

    Uses WGS84 and the five-character commune plus four-character IRIS suffix.
    CSZ (commune sans zonage) has the IRIS suffix 0000. Weight counts
    establishments. English reach counts destination points (areas for jobs),
    irrespective of their weight. No employee counts inferred from bands.
    """
    import duckdb

    with duckdb.connect(":memory:") as db:
        db.execute("SET memory_limit='2GB'")
        db.execute("SET threads=4")
        frame = db.execute(
            """
            SELECT g.plg_code_commune ||
                       CASE WHEN g.plg_iris = 'CSZ' THEN '0000' ELSE g.plg_iris END AS area_id,
                   avg(try_cast(g.x_longitude AS double)) AS lon,
                   avg(try_cast(g.y_latitude AS double)) AS lat,
                   count(*) AS weight
            FROM read_parquet(?) g
            SEMI JOIN (
                SELECT cast(siret AS varchar) AS siret FROM read_parquet(?)
                WHERE etatAdministratifEtablissement='A' AND caractereEmployeurEtablissement='O'
            ) s ON cast(g.siret AS varchar) = s.siret
            WHERE regexp_full_match(g.plg_code_commune, '[0-9][0-9AB][0-9]{3}')
              AND left(g.plg_code_commune, 2) NOT IN ('97', '98')
              AND (g.plg_iris = 'CSZ' OR regexp_full_match(g.plg_iris, '[0-9]{4}'))
              AND try_cast(g.x_longitude AS double) BETWEEN ? AND ?
              AND try_cast(g.y_latitude AS double) BETWEEN ? AND ?
            GROUP BY area_id ORDER BY area_id
        """,
            [str(geo), str(stock), FR_BBOX[0], FR_BBOX[2], FR_BBOX[1], FR_BBOX[3]],
        ).df()
    frame = frame.loc[metropolitan(frame)]
    return frame.assign(
        dest_type="jobs",
        dest_id="sirene-" + frame.area_id,
        source="INSEE Sirene active employer establishments per IRIS",
    )


def write_points(points: dict[str, pd.DataFrame], processed: Path) -> None:
    processed.mkdir(parents=True, exist_ok=True)
    for kind, frame in points.items():
        if frame.empty or frame.dest_id.duplicated().any() or not metropolitan(frame).all():
            raise ValueError(f"Invalid France {kind} points")
        path = processed / f"destinations_{kind}.parquet"
        if kind in SHARED_TYPES:
            with TemporaryDirectory(dir=processed) as temp:
                write_destination_frame(frame, Path(temp), "france", kind).replace(path)
        else:
            atomic_parquet(frame, path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--download", action="store_true", help="Fetch missing official FR-3 inputs"
    )
    parser.add_argument(
        "--cached-bpe24", action="store_true", help="Allow the labelled 2024 BPE fallback"
    )
    args = parser.parse_args()
    raw = data_dir() / "raw/france"
    processed = data_dir() / "processed/france"
    with run_timings("france"):
        with StageTimer("france", "fr3.source_manifest"):
            records = fetch_sources(raw, args.download)
        bpe = raw / "destinations/BPE25.parquet"
        if not bpe.is_file() and args.cached_bpe24:
            bpe = raw / "destinations/bpe24.parquet"
        if records.get(str(bpe.relative_to(raw)), {}).get("sha256"):
            with StageTimer("france", "fr3.bpe"):
                write_points(bpe_points(bpe), processed)
        geo, stock = (raw / f"destinations/sirene_{part}.parquet" for part in ("geo", "stock"))
        if all(records[str(p.relative_to(raw))]["sha256"] for p in (stock, geo)):
            with StageTimer("france", "fr3.sirene"):
                write_points({"jobs": job_points(stock, geo)}, processed)
        missing = [name for name in SOURCES if not records[name]["sha256"]]
        if missing:
            raise SystemExit("Missing FR-3 inputs: " + ", ".join(missing))


if __name__ == "__main__":
    main()
