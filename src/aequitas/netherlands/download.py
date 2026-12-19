"""Download helpers for OVapi, CBS geography and Netherlands WP-4 sources."""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import shutil
import zipfile
from collections.abc import Callable, Sized
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote, urljoin, urlsplit
from xml.etree import ElementTree

import geopandas as gpd
import numpy as np
import pandas as pd
import requests
import shapely
from loguru import logger

from aequitas.ingestion.download import _stream_to, refresh_gtfs_zip
from aequitas.netherlands.constants import (
    KERNCIJFERS_TABLE,
    KERNCIJFERS_TYPED,
    OVAPI_GTFS_URL,
    OVAPI_GTFS_URL_ALT,
    SES_WOA_PERIOD,
    SES_WOA_TABLE,
    SES_WOA_TYPED,
    WIJKBUURT_2024_URL,
    WIJKBUURT_2025_URL,
)

_TIMEOUT = (30, 600)
_PAGE = 10_000


def ovapi_gtfs_path(raw_dir: Path) -> Path | None:
    dest = raw_dir / "ovapi" / "gtfs-nl.zip"
    if dest.exists() and dest.stat().st_size > 1_000_000 and zipfile.is_zipfile(dest):
        return dest
    return None


def download_ovapi_gtfs(raw_dir: Path, *, refresh: bool = True, stamp: str | None = None) -> Path:
    """Fetch OVapi gtfs-nl.zip; latest unless refresh=False."""
    dest = raw_dir / "ovapi" / "gtfs-nl.zip"
    try:
        res = refresh_gtfs_zip(
            (OVAPI_GTFS_URL, OVAPI_GTFS_URL_ALT),
            dest,
            raw_dir=raw_dir,
            source="ovapi",
            stamp=stamp,
            refresh=refresh,
            min_bytes=1_000_000,
        )
    except RuntimeError as exc:
        raise RuntimeError(f"OVapi GTFS download failed: {exc}") from exc
    dest.with_suffix(".zip.url.txt").write_text(res.url + "\n", encoding="utf-8")
    return res.path


def _odata_pages(url: str, dest_parquet: Path) -> Path:
    dest_parquet.parent.mkdir(parents=True, exist_ok=True)
    frames: list[pd.DataFrame] = []
    skip = 0
    session = requests.Session()
    while True:
        joiner = "&" if "?" in url else "?"
        page_url = f"{url}{joiner}$format=json&$top={_PAGE}&$skip={skip}"
        logger.info("ODataFeed {} skip={}", dest_parquet.name, skip)
        resp = session.get(page_url, timeout=_TIMEOUT)
        resp.raise_for_status()
        payload = resp.json()
        rows = payload.get("value") or []
        if not rows:
            break
        frames.append(pd.DataFrame(rows))
        if len(rows) < _PAGE:
            break
        skip += _PAGE
        if skip > 200_000:
            break
    if not frames:
        raise RuntimeError(f"OData returned no rows: {url}")
    out = pd.concat(frames, ignore_index=True)
    out.to_parquet(dest_parquet, index=False)
    dest_parquet.with_suffix(".parquet.url.txt").write_text(url + "\n", encoding="utf-8")
    logger.info("Wrote {} rows → {}", len(out), dest_parquet)
    return dest_parquet


def download_ses_woa(raw_dir: Path) -> Path:
    dest = raw_dir / "netherlands" / f"ses_woa_{SES_WOA_TABLE}_2023.parquet"
    if dest.exists() and dest.stat().st_size > 10_000:
        return dest
    filt = quote(f"Perioden eq '{SES_WOA_PERIOD}'")
    url = f"{SES_WOA_TYPED}?$filter={filt}"
    return _odata_pages(url, dest)


def download_kerncijfers(raw_dir: Path) -> Path:
    dest = raw_dir / "netherlands" / f"kerncijfers_{KERNCIJFERS_TABLE}.parquet"
    if dest.exists() and dest.stat().st_size > 10_000:
        return dest
    return _odata_pages(KERNCIJFERS_TYPED, dest)


def download_wijkbuurtkaart(raw_dir: Path) -> Path:
    dest = raw_dir / "netherlands" / "WijkBuurtkaart_2024_v2.zip"
    if dest.exists() and dest.stat().st_size > 1_000_000:
        return dest
    last: Exception | None = None
    for url in (WIJKBUURT_2024_URL, WIJKBUURT_2025_URL):
        try:
            _stream_to(url, dest if "2024" in url else raw_dir / "netherlands" / Path(url).name)
            out = dest if dest.exists() else raw_dir / "netherlands" / Path(url).name
            if out.stat().st_size < 1_000_000:
                raise RuntimeError(f"too small: {out}")
            out.with_suffix(".zip.url.txt").write_text(url + "\n", encoding="utf-8")
            logger.info("Saved {} from {}", out.name, url)
            return out
        except Exception as exc:  # noqa: BLE001
            last = exc
            logger.warning("Wijk- en Buurtkaart failed ({}): {}", url, exc)
    raise RuntimeError(f"Wijk- en Buurtkaart download failed: {last}")


def download_provincie_geojson(raw_dir: Path, public_boundaries: Path | None = None) -> Path | None:
    """PDOK / CBS provincie polygons for SVG fallback (never a GB frame)."""
    dest = raw_dir / "netherlands" / "provincies.geojson"
    urls = (
        "https://cartomap.github.io/nl/wgs84/provincie_2024.geojson",
        "https://cartomap.github.io/nl/wgs84/provincie_2023.geojson",
    )
    if dest.exists() and dest.stat().st_size > 5_000:
        _copy_public(dest, public_boundaries)
        return dest
    last: Exception | None = None
    for url in urls:
        try:
            _stream_to(url, dest)
            if dest.stat().st_size < 5_000:
                raise RuntimeError("too small")
            dest.with_suffix(".geojson.url.txt").write_text(url + "\n", encoding="utf-8")
            _copy_public(dest, public_boundaries)
            return dest
        except Exception as exc:  # noqa: BLE001
            last = exc
            logger.warning("Provincie geojson {}: {}", url, exc)
    logger.warning("Provincie polygons missing: {}", last)
    return dest if dest.exists() else None


def _copy_public(src: Path, public_boundaries: Path | None) -> None:
    if public_boundaries is None:
        return
    public_boundaries.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, public_boundaries)


def write_download_manifest(raw_dir: Path, facts: dict) -> Path:
    dest = raw_dir / "netherlands" / "phase0_counts.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(facts, indent=2), encoding="utf-8")
    return dest


# The ODataFeed endpoints page large tables; ODataApi rejects more than 10,000 records.
_CBS = "https://opendata.cbs.nl/ODataFeed/odata"
_THIRD_PARTY = "https://dataderden.cbs.nl/ODataFeed/odata"
CRIME_URL = f"{_THIRD_PARTY}/47018NED/TypedDataSet"
CRIME_YEAR = "2025"
HEALTH_TABLE = "50150NED"
HEALTH_YEAR = "2024"
HEALTH_URL = f"{_THIRD_PARTY}/{HEALTH_TABLE}/TypedDataSet"
NABIJHEID_URL = f"{_CBS}/86134NED/TypedDataSet"
LEEFBAAROMETER_URL = (
    "https://www.leefbaarometer.nl/resources/open-data-leefbaarometer-meting-2024.zip"
)
DOVA_NETEX_URL = "https://data.ndovloket.nl/netex/enum/"
# Registry network codes for rail, ferry, shuttle and foreign areas (not bus concessions).
DOVA_NON_BUS = r"RAIL-.+|HGL-R|RTD-R|WATERBUS|WTR|FFVB|FFHM|PARKSHUT|ASL|SLA|BE|DE"
DOVA_MIN_AREA_SHARE = 0.5
# Four municipality digits followed by a four-character neighbourhood suffix.
# Amsterdam and other municipalities publish alphanumeric suffixes.
BUURT_CODE = r"BU[0-9]{4}[0-9A-Z]{4}"


def require_wp4_space(path: Path, reserved_bytes: int = 0) -> None:
    volume = next(p for p in (path, *path.parents) if p.exists())
    if shutil.disk_usage(volume).free - reserved_bytes < 5 * 1024**3:
        raise OSError(f"WP-4 needs at least 5 GiB free after writing to {volume}")


def file_receipt(path: Path, url: str, rows: int, minimum: int) -> dict:
    """Record an existing snapshot and enforce the expected minimum input size."""
    if rows < minimum:
        raise ValueError(f"{path.name}: {rows:,} rows, expected at least {minimum:,}")
    with path.open("rb") as stream:
        sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    return {
        "url": url,
        "date": datetime.fromtimestamp(path.stat().st_mtime, UTC).date().isoformat(),
        "sha256": sha256,
        "size_bytes": path.stat().st_size,
        "rows": rows,
        "minimum_rows": minimum,
    }


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def statline_table_info(url: str) -> dict:
    """Read the publisher's title, period and last-modified date for a StatLine table."""
    base = re.match(r"https://[^/]+/ODataFeed/odata/[0-9A-Z]+", url)
    if base is None:
        raise ValueError(f"Not a StatLine OData URL: {url}")
    response = requests.get(
        base[0] + "/TableInfos", params={"$format": "json"}, timeout=(10, 90)
    )
    response.raise_for_status()
    [info] = response.json()["value"]
    return {
        "table": info["Identifier"],
        "title": info["Title"],
        "period": info["Period"],
        "modified": info["Modified"],
        "reason_delivery": info.get("ReasonDelivery"),
    }


def write_wp4_artifact(value: pd.DataFrame | dict, path: Path) -> None:
    """Publish an already validated artifact with a same-volume rename."""
    require_wp4_space(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as tmp:
        staged = Path(tmp) / path.name
        if isinstance(value, pd.DataFrame):
            value.to_parquet(staged, index=False)
        else:
            staged.write_text(
                json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
        staged.replace(path)


def _statline_rows(url: str, params: dict) -> tuple[pd.DataFrame, str, str]:
    """Read every page and check the provider's total when available.

    The ODataFeed endpoints omit inline counts and ignore $filter on $count, so a
    feed read is complete when the server's nextLink chain ends.
    """
    query = {"$format": "json", "$inlinecount": "allpages", **params}
    seen = set()
    frames = []
    count = None
    digest = hashlib.sha256()
    origin = urlsplit(url).netloc
    with requests.Session() as session:
        while url:
            response = session.get(url, params=query, timeout=(10, 90))
            response.raise_for_status()
            if response.url in seen:
                raise ValueError("Repeated StatLine page")
            if not seen:
                first_url = response.url
            seen.add(response.url)
            digest.update(response.content)
            payload = response.json()
            frames.append(pd.DataFrame(payload["value"]))
            reported = payload.get("odata.count", payload.get("@odata.count"))
            if reported is not None:
                if count is not None and count != int(reported):
                    raise ValueError("StatLine row count changed while paging")
                count = int(reported)
            link = payload.get("odata.nextLink", payload.get("@odata.nextLink"))
            url = urljoin(response.url, link) if link else ""
            if url and (urlsplit(url).scheme != "https" or urlsplit(url).netloc != origin):
                raise ValueError("Unexpected StatLine pagination host")
            query = None
    frame = pd.concat(frames, ignore_index=True)
    if count is not None and len(frame) != count:
        raise ValueError(f"Incomplete StatLine extract: {len(frame):,} of {count:,} rows")
    if "ID" in frame and frame.ID.duplicated().any():
        raise ValueError("Duplicate rows in StatLine extract")
    return frame, first_url, digest.hexdigest()


def wp4_statline(
    raw_dir: Path,
    name: str,
    url: str,
    params: dict,
    minimum: int,
    *,
    download: bool,
    transform: Callable[[pd.DataFrame], pd.DataFrame] | None = None,
) -> tuple[pd.DataFrame, dict]:
    """Refresh a StatLine extract when download is set; otherwise read the verified snapshot.

    ``transform`` is the caller's full parse. A fresh extract replaces the snapshot only
    after it passes, so a large but unusable extract never overwrites the last good one.
    """
    parse = transform or (lambda frame: frame)
    path = raw_dir / "netherlands" / "wp4" / f"{name}.parquet"
    receipt_path = path.with_suffix(".json")
    if not download:
        if not path.is_file():
            raise FileNotFoundError(f"No local snapshot of {name}")
        saved = json.loads(receipt_path.read_text(encoding="utf-8"))
        frame = pd.read_parquet(path)
        current = file_receipt(path, saved["url"], len(frame), minimum)
        if (current["sha256"], current["rows"]) != (saved["sha256"], saved["rows"]):
            raise ValueError(f"{name}: snapshot does not match its receipt")
        return parse(frame), saved
    staged = stage_statline(raw_dir, name, url, params, minimum)
    parsed = parse(staged.frame)
    return parsed, staged.commit()


@dataclass
class StagedStatline:
    """A fresh StatLine extract held in memory until the caller has validated it."""

    path: Path
    frame: pd.DataFrame
    query_url: str
    response_sha: str
    table: dict
    minimum: int

    def commit(self) -> dict:
        write_wp4_artifact(self.frame, self.path)
        receipt = file_receipt(self.path, self.query_url, len(self.frame), self.minimum)
        receipt.update(
            retrieved_at=_now(), response_sha256=self.response_sha, source_table=self.table
        )
        write_wp4_artifact(receipt, self.path.with_suffix(".json"))
        return receipt


def stage_statline(
    raw_dir: Path, name: str, url: str, params: dict, minimum: int
) -> StagedStatline:
    table = statline_table_info(url)
    frame, query_url, response_sha = _statline_rows(url, params)
    if not minimum <= len(frame):
        raise ValueError(f"{name}: {len(frame):,} rows, expected at least {minimum:,}")
    path = raw_dir / "netherlands" / "wp4" / f"{name}.parquet"
    return StagedStatline(path, frame, query_url, response_sha, table, minimum)


def wp4_file[T: Sized](
    path: Path, url: str, read: Callable[[Path], T], minimum: int, *, download: bool
) -> tuple[T, dict]:
    """Refresh source bytes when download is set; the old copy stays until the new one passes.

    Without download, read the local copy and check it against its receipt.
    """
    receipt_path = path.with_name(path.name + ".wp4.json")
    if not download:
        if not path.is_file():
            raise FileNotFoundError(f"No local {path.name}")
        frame = read(path)
        current = file_receipt(path, url, len(frame), minimum)
        if not receipt_path.is_file():
            return frame, current
        saved = json.loads(receipt_path.read_text(encoding="utf-8"))
        if (current["sha256"], current["rows"]) != (saved["sha256"], saved["rows"]):
            raise ValueError(f"{path.name}: source bytes do not match their download receipt")
        return frame, saved
    require_wp4_space(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as tmp:
        staged = Path(tmp) / path.name
        with requests.get(url, stream=True, timeout=(10, 90)) as response:
            response.raise_for_status()
            require_wp4_space(staged, int(response.headers.get("Content-Length", "0")))
            with staged.open("wb") as stream:
                for chunk in response.iter_content(1024 * 1024):
                    require_wp4_space(staged, len(chunk))
                    stream.write(chunk)
            resolved_url = response.url
            last_modified = response.headers.get("Last-Modified")
        frame = read(staged)
        receipt = file_receipt(staged, resolved_url, len(frame), minimum)
        receipt["retrieved_at"] = _now()
        if last_modified:
            receipt["source_last_modified"] = last_modified
        shutil.move(staged, path)
    write_wp4_artifact(receipt, receipt_path)
    return frame, receipt


def cbs_numeric(series: pd.Series, *, signed: bool = False) -> pd.Series:
    values = pd.to_numeric(series, errors="coerce").astype(float)
    # CBS uses large negative integer sentinels. SES-WOA observations can be negative.
    return values.where(np.isfinite(values) & (values > -99900 if signed else values >= 0))


def _column(frame: pd.DataFrame, *stems: str) -> str:
    for stem in stems:
        matches = [
            c
            for c in frame
            if c == stem or (c.startswith(stem + "_") and c.rsplit("_", 1)[1].isdigit())
        ]
        if len(matches) == 1:
            return matches[0]
    raise ValueError(f"Missing or ambiguous StatLine column: {' / '.join(stems)}")


def buurt_values(frame: pd.DataFrame, columns: dict, *, signed: bool = False) -> pd.DataFrame:
    key = _column(frame, "buurt_code", "WijkenEnBuurten", "RegioS", "RegioCode", "Codering")
    result = pd.DataFrame({"buurt_code": frame[key].astype("string").str.strip()})
    for name, stems in columns.items():
        result[name] = cbs_numeric(frame[_column(frame, *stems)], signed=signed)
    result = result.loc[result.buurt_code.str.fullmatch(BUURT_CODE, na=False)].copy()
    if result.empty or result.buurt_code.duplicated().any():
        raise ValueError("Expected one source observation per Dutch buurt")
    return result


def _period(frame: pd.DataFrame, period: str) -> pd.DataFrame:
    return frame.loc[frame["Perioden"].astype("string").str.strip().eq(period)]


def load_wealth(path: Path) -> pd.DataFrame:
    # CBS's table order places the financial-wealth subscore between the total
    # confidence interval (28–30) and the education confidence interval (32–34).
    return buurt_values(
        _period(pd.read_parquet(path), SES_WOA_PERIOD),
        {"wealth_score": ("GemiddeldeScore_31",)},
        signed=True,
    )


def _crime_values(frame: pd.DataFrame) -> pd.DataFrame:
    return buurt_values(
        _period(frame, f"{CRIME_YEAR}JJ00"),
        {"registered_crimes": ("GeregistreerdeMisdrijven",)},
    )


def download_crime_47018ned(raw_dir: Path, *, download: bool = True) -> tuple[pd.DataFrame, dict]:
    # 2025 is the latest full year (table modified 2026-11-16). After the 2026
    # redesign every year is published on the same buurt codes.
    frame, receipt = wp4_statline(
        raw_dir,
        f"crime_47018NED_{CRIME_YEAR}",
        CRIME_URL,
        {"$filter": f"Perioden eq '{CRIME_YEAR}JJ00' and SoortMisdrijf eq '0.0.0 '"},
        12_000,
        download=download,
        transform=_crime_values,
    )
    # Joined on buurt code; buurten recoded since the source division stay null.
    return frame, {**receipt, "period": CRIME_YEAR, "source_geography": "CBS buurt division 2025"}


def _adult_age_key(ages: pd.DataFrame) -> pd.Series:
    keys = ages.loc[
        ages.Title.str.strip()
        .str.casefold()
        .isin({"18 jaar of ouder", "18 jaar en ouder", "18+", "totaal", "totaal 18+"}),
        "Key",
    ]
    if len(keys) != 1:
        raise ValueError(f"RIVM {HEALTH_TABLE} adult population code could not be identified")
    return keys


def download_rivm_health(raw_dir: Path, *, download: bool = True) -> tuple[pd.DataFrame, dict]:
    # 50150NED (Gezondheidsmonitor 2024, buurt division 2024) supersedes 50120NED (2022).
    extra: dict = {}

    def parse(frame: pd.DataFrame) -> pd.DataFrame:
        frame = _period(frame, f"{HEALTH_YEAR}JJ00")
        age_column = next((c for c in ("Leeftijd", "Leeftijdsgroepen") if c in frame), None)
        if age_column:
            age_name = f"health_{HEALTH_TABLE}_age_codes"
            age_url = HEALTH_URL.rsplit("/", 1)[0] + "/" + age_column
            if download:
                # The age codes are committed only after the health extract passes too.
                staged = stage_statline(raw_dir, age_name, age_url, {}, 1)
                keys = _adult_age_key(staged.frame)
                extra["age_stage"] = staged
            else:
                keys, extra["age_dimension"] = wp4_statline(
                    raw_dir, age_name, age_url, {}, 1, download=False, transform=_adult_age_key
                )
            frame = frame.loc[frame[age_column].str.strip().eq(keys.iloc[0].strip())]
        return buurt_values(
            frame,
            {
                "long_term_condition_pct": (
                    "LangdurigeAandoening",
                    "LangdurigeAandoeningen",
                    "EenOfMeerLangdurigeAandoeningen",
                    "HeeftEenOfMeerLangdurigeAandoeningen",
                ),
                "good_health_pct": (
                    "GoedErvarenGezondheid",
                    "ErvarenGezondheid",
                    "ErvarenGezondheidGoedZeerGoed",
                    "GoedOfZeerGoedErvarenGezondheid",
                ),
            },
        )

    frame, receipt = wp4_statline(
        raw_dir,
        f"health_{HEALTH_TABLE}_{HEALTH_YEAR}",
        HEALTH_URL,
        {"$filter": f"Perioden eq '{HEALTH_YEAR}JJ00' and Marges eq 'MW00000'"},
        12_000,
        download=download,
        transform=parse,
    )
    if "age_stage" in extra:
        extra["age_dimension"] = extra.pop("age_stage").commit()
    receipt = {**receipt, **extra}
    # Joined on buurt code to 2024 geography; recoded buurten stay null.
    return frame, {**receipt, "period": HEALTH_YEAR, "source_geography": "CBS buurt division 2024"}


def download_nabijheid_86134ned(
    raw_dir: Path, *, download: bool = True
) -> tuple[pd.DataFrame, dict]:
    def parse(frame: pd.DataFrame) -> pd.DataFrame:
        if "Perioden" in frame:
            frame = _period(frame, "2024JJ00")
        return buurt_values(
            frame,
            {
                "km_gp": ("AfstandTotHuisartsenpraktijk",),
                "km_supermarket": ("AfstandTotGroteSupermarkt",),
                "km_school": (
                    "AfstandTotSchool_60",
                    "AfstandTotBasisschool",
                    "AfstandTotBasisonderwijs",
                    "AfstandTotSchool",
                ),
            },
        )

    return wp4_statline(
        raw_dir,
        "nabijheid_86134NED_2024",
        NABIJHEID_URL,
        {},
        12_000,
        download=download,
        transform=parse,
    )


def _read_leefbaarometer(path: Path) -> pd.DataFrame:
    with zipfile.ZipFile(path) as archive:
        [member] = [
            n
            for n in archive.namelist()
            if Path(n).name == "Leefbaarometer-scores buurten 2002-2024.csv"
        ]
        with archive.open(member) as stream:
            frame = pd.read_csv(stream, usecols=["bu_code", "jaar", "fys"])
    frame = frame.loc[frame.jaar.eq(2024)].rename(columns={"bu_code": "buurt_code"})
    return buurt_values(frame, {"leefbaarometer_fys": ("fys",)}, signed=True)


def download_leefbaarometer(raw_dir: Path, *, download: bool = True) -> tuple[pd.DataFrame, dict]:
    path = raw_dir / "netherlands/leefbaarometer/open-data-leefbaarometer-meting-2024.zip"
    return wp4_file(path, LEEFBAAROMETER_URL, _read_leefbaarometer, 10_000, download=download)


def _dova_members(path: Path, element: str) -> list[dict]:
    with gzip.open(path) as stream:
        root = ElementTree.parse(stream).getroot()
    members = []
    for member in root.findall(f".//{{*}}members/{{*}}{element}"):
        code = member.findtext("{*}ShortName")
        if code and member.get("id"):
            members.append(
                {"id": member.get("id"), "code": code.strip(), "name": member.findtext("{*}Name")}
            )
    return members


def download_dova_register(raw_dir: Path, *, download: bool, report: dict) -> None:
    """Fetch DOVA's official NeTEx lists and record authority and concession counts."""
    folder = raw_dir / "netherlands/wp4"

    def read_index(path: Path) -> list[str]:
        data = path.read_text()
        return sorted(
            set(re.findall(r"NeTEx_DOVA_(?:authorities|networks)_\d{4}-\d{2}-\d{2}\.xml\.gz", data))
        )

    names, report["dova_index"] = wp4_file(
        folder / "dova_enum_index.html",
        DOVA_NETEX_URL,
        read_index,
        2,
        download=download,
    )
    for kind, tag, minimum in (("authorities", "Authority", 12), ("networks", "Network", 20)):
        candidates = [name for name in names if name.startswith(f"NeTEx_DOVA_{kind}_")]
        if not candidates:
            raise ValueError(f"DOVA registry has no {kind} export")
        name = max(candidates)
        _, report[f"dova_{kind}"] = wp4_file(
            folder / name,
            urljoin(DOVA_NETEX_URL, name),
            lambda path, tag=tag: _dova_members(path, tag),
            minimum,
            download=download,
        )


def _gml_ring(ring: ElementTree.Element) -> list[tuple[float, float]]:
    values = [float(v) for v in ring.findtext("{*}LinearRing/{*}posList").split()]
    return list(zip(values[::2], values[1::2], strict=True))


def dova_bus_zones(networks: Path, authorities: Path, as_of: str) -> gpd.GeoDataFrame:
    """Bus concession areas (RD New) with the authority DOVA records for each."""
    names = {m["id"]: m["name"] for m in _dova_members(authorities, "Authority")}
    with gzip.open(networks) as stream:
        members = ElementTree.parse(stream).getroot().find(".//{*}members")
    granted = {}
    for network in members.findall("{*}Network"):
        code = network.findtext("{*}ShortName").strip()
        end = network.findtext("{*}ValidBetween/{*}ToDate")
        # Announced successor concessions count; ended and non-bus concessions do not.
        if re.fullmatch(DOVA_NON_BUS, code) or (end and end[:10] < as_of):
            continue
        granted[code] = names[network.find("{*}AuthorityRef").get("ref")]
    records = []
    for zone in members.findall("{*}TransportAdministrativeZone"):
        code = zone.findtext("{*}ShortName").strip()
        if code not in granted:
            continue
        parts = [
            shapely.Polygon(
                _gml_ring(polygon.find("{*}exterior")),
                [_gml_ring(ring) for ring in polygon.findall("{*}interior")],
            )
            for polygon in zone.iterfind(".//{*}Polygon")
        ]
        if parts:
            geometry = shapely.union_all([shapely.make_valid(part) for part in parts])
            records.append((code, granted[code], geometry))
    return gpd.GeoDataFrame(
        records,
        columns=["concession", "concessieverlener", "geometry"],
        geometry="geometry",
        crs=28992,
    )


def assign_authorities(geography: gpd.GeoDataFrame, zones: gpd.GeoDataFrame) -> pd.DataFrame:
    """Give each gemeente the one authority whose bus concessions cover most of its land."""
    land = geography[["gm_code", "geometry"]].to_crs(28992).dissolve("gm_code").reset_index()
    areas = zones[["concessieverlener", "geometry"]].dissolve("concessieverlener").reset_index()
    parts = gpd.overlay(land, areas.to_crs(28992), how="intersection", keep_geom_type=True)
    totals = pd.Series(land.geometry.area.to_numpy(), index=land.gm_code)
    parts["authority_area_share"] = parts.geometry.area / parts.gm_code.map(totals)
    major = parts.loc[parts.authority_area_share.gt(DOVA_MIN_AREA_SHARE)]
    # Overlapping majorities are ambiguous, so the gemeente stays null.
    major = major.loc[~major.gm_code.duplicated(keep=False)]
    columns = ["gm_code", "concessieverlener", "authority_area_share"]
    return pd.DataFrame(major[columns]).reset_index(drop=True)


def download_dova_concessions(
    raw_dir: Path, geography: gpd.GeoDataFrame, *, download: bool = True
) -> tuple[pd.DataFrame, dict]:
    """Map gemeenten to OV authorities from DOVA's official NeTEx concession polygons."""
    register: dict = {}
    download_dova_register(raw_dir, download=download, report=register)
    folder = raw_dir / "netherlands/wp4"
    paths = {
        kind: folder / register[f"dova_{kind}"]["url"].rsplit("/", 1)[1]
        for kind in ("authorities", "networks")
    }
    as_of = re.search(r"\d{4}-\d{2}-\d{2}", paths["networks"].name)[0]
    zones = dova_bus_zones(paths["networks"], paths["authorities"], as_of)
    frame = assign_authorities(geography, zones)
    receipt = file_receipt(paths["networks"], register["dova_networks"]["url"], len(frame), 300)
    receipt.update(
        rows_unit="gemeenten mapped",
        registry_date=as_of,
        bus_concessions=sorted(zones.concession),
        rule=(
            f"One authority covers more than {DOVA_MIN_AREA_SHARE:.0%} of gemeente land "
            "with current or announced bus concessions"
        ),
        lowest_assigned_share=round(float(frame.authority_area_share.min()), 4),
        register=register,
    )
    return frame, receipt
