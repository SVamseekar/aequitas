"""Build Netherlands WP-4 buurt inputs and routing destinations.

Run uv run --no-sync --with osmium python -m aequitas.netherlands.destinations
[--download]. The builder writes country-keyed Parquet inputs without rebuilding
the served warehouse.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
import zipfile
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

import geopandas as gpd
import numpy as np
import pandas as pd
import pyogrio
import requests
import shapely

from aequitas.analytics.destinations import OPTIONAL_COLUMNS, REQUIRED_COLUMNS
from aequitas.core.datastore import data_dir
from aequitas.ireland.air_quality import EEA_RIMM_URLS, zonal_mean_raster
from aequitas.netherlands.constants import (
    KERNCIJFERS_TYPED,
    SES_WOA_TYPED,
    WIJKBUURT_2024_URL,
    WIJKBUURT_2025_URL,
)
from aequitas.netherlands.download import (
    BUURT_CODE,
    CRIME_URL,
    DOVA_NETEX_URL,
    HEALTH_URL,
    LEEFBAAROMETER_URL,
    NABIJHEID_URL,
    cbs_numeric,
    download_crime_47018ned,
    download_dova_concessions,
    download_leefbaarometer,
    download_nabijheid_86134ned,
    download_rivm_health,
    file_receipt,
    load_wealth,
    require_wp4_space,
    wp4_file,
    wp4_statline,
    write_wp4_artifact,
)

OSM_URL = "https://download.geofabrik.de/europe/netherlands-latest.osm.pbf"
# Published 2026-11-05, reference date March 2026; listed on
# https://www.vzinfo.nl/ziekenhuiszorg/regionaal/locaties.
HOSPITAL_URL = "https://www.vzinfo.nl/sites/default/files/2026-11/Ziekenhuis_locaties_rivm_2026.xlsx"
HOSPITAL_FILE = "hospitals_vzinfo/Ziekenhuis_locaties_rivm_2026.xlsx"
PDOK_URL = "https://api.pdok.nl/bzk/locatieserver/search/v3_1/free"
PDOK_WORKERS = 6
PDOK_ATTEMPTS = 4
PDOK_BACKOFF_S = 2.0
JOBS_URL = "https://opendata.cbs.nl/ODataFeed/odata/83582NED/TypedDataSet"
DUO_URLS = {
    "bo": "https://onderwijsdata.duo.nl/dataset/786f12ea-6224-42fd-ab72-de4d7d879535/resource/"
    "dcc9c9a5-6d01-410b-967f-810557588ba4/download/vestigingenbo.csv",
    "vo": "https://onderwijsdata.duo.nl/dataset/c8e6ffdd-cc2b-44ee-880f-0ff03f72e868/resource/"
    "5187f8d5-ff9c-4284-8e06-4311f0354956/download/vestigingenvo.csv",
}
DEST_TYPES = ("jobs", "school", "hospital", "gp", "supermarket")
DEST_COLUMNS = (*REQUIRED_COLUMNS, *OPTIONAL_COLUMNS)
SOURCE_UNAVAILABLE = "Source table unavailable for this build."
SUPPRESSED_BY_SOURCE = "Published as suppressed or missing by the source (statistical secrecy)."
POPULATION_UNPUBLISHED = "Buurt population is suppressed or unpublished, so no rate per 1,000."
NO_POPULATION = "No residents in this buurt, so a rate per 1,000 is undefined."
ABSENT_FROM_SOURCE = "Area code not in the source table (recoded or outside its geography)."

SOURCE_COLUMNS = {
    "d5": ("wealth_score",),
    "d9a": ("long_term_condition_pct", "good_health_pct"),
    "d9c": ("registered_crimes",),
    "d9d": ("leefbaarometer_fys",),
    "pm25": ("pm25_ug_m3",),
    "no2": ("no2_ug_m3",),
    "d9e": ("km_gp", "km_supermarket", "km_school"),
    "dova": ("concessieverlener",),
}


def read_buurt_geometry(archive: Path) -> tuple[gpd.GeoDataFrame, int]:
    """Read official land polygons, including zero-population industrial buurten."""
    columns = ["buurtcode", "gemeentecode", "water", "aantal_inwoners"]
    with zipfile.ZipFile(archive) as source, TemporaryDirectory() as tmp:
        [member] = [name for name in source.namelist() if name.endswith(".gpkg")]
        require_wp4_space(Path(tmp), source.getinfo(member).file_size)
        layer = pyogrio.read_dataframe(
            source.extract(member, tmp), layer="buurten", columns=columns
        )
    usable = layer.water.eq("NEE") & layer.buurtcode.str.fullmatch(BUURT_CODE, na=False)
    frame = (
        layer.loc[usable]
        .rename(
            columns={
                "buurtcode": "buurt_code",
                "gemeentecode": "gm_code",
                "aantal_inwoners": "population",
            }
        )
        .drop(columns="water")
        .reset_index(drop=True)
    )
    if (
        frame.buurt_code.duplicated().any()
        or frame.geometry.is_empty.any()
        or frame.geometry.isna().any()
    ):
        raise ValueError("Invalid CBS buurt geography")
    frame["population"] = cbs_numeric(frame.population)
    frame.geometry = frame.geometry.make_valid()
    return frame, len(layer)


def load_rimm(raw: Path, geography: gpd.GeoDataFrame, pollutant: str) -> tuple[pd.DataFrame, dict]:
    """Use only the 2022 concentration image from each supplied RIMM archive."""
    url = EEA_RIMM_URLS[pollutant][0]
    folder = raw / "eea_rimm"
    path = folder / url.split("/")[-2]
    token = "pm2.5" if pollutant == "pm25" else "no2"
    pattern = f"air_quality.{token}_1km_s_20220101_20221231_eu_epsg.3035_v20250306.tif"
    tif = folder / pattern
    if tif.is_file():
        means = zonal_mean_raster(geography, tif)
        receipt = file_receipt(tif, url, int(means.notna().sum()), 10_000)
        receipt["raster_member"] = pattern
        return pd.DataFrame(
            {"buurt_code": geography.buurt_code, f"{pollutant}_ug_m3": means}
        ), receipt
    with zipfile.ZipFile(path) as archive, TemporaryDirectory() as tmp:
        [member] = [n for n in archive.namelist() if Path(n).name == pattern]
        require_wp4_space(Path(tmp), archive.getinfo(member).file_size)
        tif = Path(archive.extract(member, tmp))
        means = zonal_mean_raster(geography, tif)
        receipt = file_receipt(path, url, int(means.notna().sum()), 10_000)
        receipt["raster_member"] = member
    return pd.DataFrame({"buurt_code": geography.buurt_code, f"{pollutant}_ug_m3": means}), receipt


def join_wp4(
    geography: gpd.GeoDataFrame, sources: dict[str, pd.DataFrame], report: dict
) -> pd.DataFrame:
    out = pd.DataFrame(geography[["buurt_code", "gm_code", "population"]])
    for key, columns in SOURCE_COLUMNS.items():
        rows = sources.get(key)
        if rows is None:
            for column in columns:
                out[column] = pd.Series(index=out.index, dtype="string" if key == "dova" else float)
                out[f"{column}_reason"] = pd.Series(
                    SOURCE_UNAVAILABLE, index=out.index, dtype="string"
                )
            report[key]["buurt_coverage"] = dict.fromkeys(columns, 0)
            continue
        field = "gm_code" if key == "dova" else "buurt_code"
        out = out.merge(
            rows[[field, *columns]].assign(**{f"_in_{key}": True}),
            on=field,
            how="left",
            validate="many_to_one" if key == "dova" else "one_to_one",
        )
        listed = out.pop(f"_in_{key}").eq(True)
        for column in columns:
            reason = pd.Series(pd.NA, index=out.index, dtype="string")
            reason = reason.mask(out[column].isna() & listed, SUPPRESSED_BY_SOURCE)
            out[f"{column}_reason"] = reason.mask(out[column].isna() & ~listed, ABSENT_FROM_SOURCE)
        report[key]["source_rows"] = len(rows)
        report[key]["buurt_coverage"] = {col: int(out[col].notna().sum()) for col in columns}
    out["crime_per_1k"] = (
        out.registered_crimes.div(out.population.where(out.population.gt(0))) * 1000
    )
    out["environment_deprivation"] = -out.leefbaarometer_fys
    out["mean_service_distance_km"] = out[["km_gp", "km_school", "km_supermarket"]].mean(
        axis=1, skipna=False
    )
    population_reason = pd.Series(pd.NA, index=out.index, dtype="string")
    population_reason = population_reason.mask(out.population.eq(0), NO_POPULATION)
    population_reason = population_reason.mask(out.population.isna(), POPULATION_UNPUBLISHED)
    out["crime_per_1k_reason"] = out.registered_crimes_reason.fillna(
        population_reason.where(out.crime_per_1k.isna())
    )
    out["environment_deprivation_reason"] = out.leefbaarometer_fys_reason
    out["mean_service_distance_km_reason"] = (
        out.km_gp_reason.fillna(out.km_school_reason).fillna(out.km_supermarket_reason)
    )
    return out


def empty_destinations() -> pd.DataFrame:
    return pd.DataFrame(
        {
            col: pd.Series(dtype=float if col in {"lat", "lon", "weight"} else "string")
            for col in DEST_COLUMNS
        }
    )


def in_country_points(points: gpd.GeoDataFrame, geography: gpd.GeoDataFrame) -> pd.DataFrame:
    """Assign each point to a CBS land polygon, dropping cross-border points."""
    points = points.to_crs(4326).reset_index(drop=True)
    joined = gpd.sjoin(
        points,
        geography[["buurt_code", "geometry"]].to_crs(4326),
        how="inner",
        predicate="intersects",
    )
    joined = joined.sort_values("buurt_code").loc[lambda f: ~f.index.duplicated()]
    joined["area_id"] = joined.buurt_code
    joined["lon"] = joined.geometry.x
    joined["lat"] = joined.geometry.y
    joined["weight"] = 1.0
    if joined.dest_id.isna().any() or joined.dest_id.duplicated().any():
        raise ValueError("Missing or duplicate destination identifiers")
    return pd.DataFrame(joined[list(DEST_COLUMNS)]).reset_index(drop=True)


def _read_hospitals(path: Path) -> pd.DataFrame:
    """Read every site of the VZinfo register; the site type travels with the name."""
    sheets = pd.read_excel(path, sheet_name=None, dtype="string")
    [sheet] = [frame for name, frame in sheets.items() if name.startswith("Ziekenhuislocaties")]
    sheet.columns = sheet.columns.str.strip()
    missing = {"Locnr", "Naam", "Straat", "Nummer", "Postcode", "Type"} - set(sheet.columns)
    if missing:
        raise ValueError(f"VZinfo hospital register lacks columns {sorted(missing)}")
    sheet = sheet.loc[sheet.Locnr.str.strip().str.fullmatch(r"\d{6}", na=False)]
    frame = pd.DataFrame(
        {
            "dest_id": "vzinfo-" + sheet.Locnr.str.strip(),
            "name": sheet.Naam.str.strip(),
            "street": sheet.Straat.str.strip(),
            "number": sheet.Nummer.str.strip(),
            "postcode": sheet.Postcode.str.strip(),
            "site_type": sheet.Type.str.strip(),
        }
    ).reset_index(drop=True)
    if frame.dest_id.duplicated().any():
        raise ValueError("Duplicate VZinfo hospital site numbers")
    return frame


def _read_duo(path: Path, level: str) -> pd.DataFrame:
    # DUO uses a semicolon separator and can publish Windows-1252 encoded names.
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        text = path.read_text(encoding="cp1252")
    # The published files are comma-separated; accept a semicolon export too.
    separator = ";" if ";" in text.split("\n", 1)[0] else ","
    frame = pd.read_csv(StringIO(text), sep=separator, dtype="string")
    frame.columns = frame.columns.str.strip().str.upper()
    frame = frame.rename(
        columns={
            "VESTIGINGSNAAM": "name",
            "STRAATNAAM": "street",
            "HUISNUMMER-TOEVOEGING": "number",
            "POSTCODE": "postcode",
        }
    )
    if "VESTIGINGSCODE" in frame:
        code = frame["VESTIGINGSCODE"].str.strip()
    else:
        code = frame["INSTELLINGSCODE"].str.strip() + "-" + frame["VESTIGINGSNUMMER"].str.strip()
    frame["dest_id"] = "duo-" + level + "-" + code
    if frame.dest_id.isna().any() or frame.dest_id.duplicated().any():
        raise ValueError("Invalid DUO site codes")
    return frame[["dest_id", "name", "street", "number", "postcode"]]


def _address_key(street: object, number: object, postcode: object) -> tuple[str, str, str]:
    return (
        " ".join(str(street).casefold().split()),
        re.sub(r"[\s-]", "", str(number).upper()),
        re.sub(r"\s", "", str(postcode).upper()),
    )


def _pdok_url(address: tuple[str, str, str]) -> str:
    _, number, postcode = address
    house = re.match(r"\d+", number)[0]
    # Filter on BAG fields; a free-text query matches thousands of unrelated addresses.
    params = {
        "q": "*:*",
        "fq": ["type:adres", f"postcode:{postcode}", f"huisnummer:{house}"],
        "rows": 100,
        "fl": "straatnaam,huisnummer,huisletter,huisnummertoevoeging,postcode,centroide_ll",
    }
    return requests.Request("GET", PDOK_URL, params=params).prepare().url


def _pdok_points(
    address: tuple[str, str, str], raw: Path, *, download: bool
) -> tuple[shapely.Point | None, dict]:
    url = _pdok_url(address)
    digest = hashlib.sha256(url.encode()).hexdigest()
    path = raw / "netherlands/wp4/pdok" / f"{digest}.json"

    def read(path: Path) -> list[dict]:
        response = json.loads(path.read_text())["response"]
        docs = response["docs"]
        if response["numFound"] != len(docs):
            raise ValueError("PDOK address query exceeded the page limit")
        return docs

    docs, receipt = wp4_file(path, url, read, 0, download=download)
    matches = set()
    for doc in docs:
        suffix = (doc.get("huisletter") or "") + (doc.get("huisnummertoevoeging") or "")
        # BAG identifies an address by postcode, house number and suffix. Registers
        # abbreviate street names, so the street is not part of the match.
        key = _address_key(doc["straatnaam"], str(doc["huisnummer"]) + suffix, doc["postcode"])
        if key[1:] == address[1:]:
            point = shapely.from_wkt(doc["centroide_ll"])
            matches.add((point.x, point.y))
    receipt = {**receipt, "bag_matches": len(matches)}
    return (shapely.Point(*next(iter(matches))) if len(matches) == 1 else None), receipt


def _valid_address(address: tuple[str, str, str]) -> bool:
    return bool(
        re.fullmatch(r"[1-9]\d{3}[A-Z]{2}", address[2])
        and re.fullmatch(r"\d+[0-9A-Z]*", address[1])
    )


def _query_pdok(
    addresses: list[tuple[str, str, str]], raw: Path, *, download: bool
) -> dict[tuple[str, str, str], tuple[shapely.Point | None, dict]]:
    """Resolve unique addresses concurrently; a failed query keeps its error message.

    Connection errors are retried, because PDOK refuses bursts of parallel queries.
    """

    def query(address: tuple[str, str, str]) -> tuple[shapely.Point | None, dict]:
        for attempt in range(PDOK_ATTEMPTS):
            try:
                return _pdok_points(address, raw, download=download)
            except requests.RequestException as exc:
                error = exc
                time.sleep(PDOK_BACKOFF_S * 2**attempt)
            except (OSError, ValueError, KeyError) as exc:
                error = exc
                break
        return None, {"url": _pdok_url(address), "error": str(error)}

    unique = sorted(set(addresses))
    with ThreadPoolExecutor(max_workers=PDOK_WORKERS) as pool:
        return dict(zip(unique, pool.map(query, unique), strict=True))


def _unmatched_reason(address: tuple[str, str, str], receipt: dict) -> str:
    if not _valid_address(address):
        return "register address lacks a valid postcode or house number"
    if "error" in receipt:
        return "PDOK query failed: " + receipt["error"]
    if receipt.get("bag_matches", 0) > 1:
        return "several BAG points share this postcode, house number and suffix"
    return "no BAG address with this postcode, house number and suffix"


def geocode_register(
    frame: pd.DataFrame,
    kind: str,
    source: str,
    raw: Path,
    geography: gpd.GeoDataFrame,
    *,
    download: bool,
    fallback: dict[tuple[str, str, str], shapely.Point] | None = None,
) -> tuple[pd.DataFrame, dict]:
    """Geocode a site register on exact BAG addresses and summarise every query."""
    rows = [
        (row, _address_key(row.street, row.number, row.postcode))
        for row in frame.itertuples(index=False)
    ]
    results = _query_pdok(
        [address for _, address in rows if _valid_address(address)], raw, download=download
    )
    records = []
    unmatched = {}
    for row, address in rows:
        point, receipt = results.get(address, (None, {}))
        label = f"{source} / PDOK BAG"
        if point is None and fallback is not None:
            point = fallback.get(address)
            label = f"{source} / OpenStreetMap exact address"
        if point is None:
            unmatched[row.dest_id] = _unmatched_reason(address, receipt)
            continue
        records.append(
            {
                "dest_id": row.dest_id,
                "name": row.name,
                "source": label,
                "dest_type": kind,
                "geometry": point,
            }
        )
    points = (
        in_country_points(gpd.GeoDataFrame(records, geometry="geometry", crs=4326), geography)
        if records
        else empty_destinations()
    )
    for dest_id in sorted({r["dest_id"] for r in records} - set(points.dest_id)):
        unmatched[dest_id] = "point lies outside the CBS land buurten"
    receipts = [receipt for _, receipt in results.values()]
    answered = pd.DataFrame([receipt for receipt in receipts if "error" not in receipt])
    errors = [receipt["error"] for receipt in receipts if "error" in receipt]
    summary = {
        "url": PDOK_URL,
        "sites": len(rows),
        "geocoded": len(points),
        "unmatched": len(unmatched),
        "unmatched_reasons": dict(Counter(unmatched.values())),
        "unmatched_ids": unmatched,
        "queries": len(receipts),
        "failed_queries": len(errors),
    }
    if errors:
        summary["error"] = errors[0]
    if not answered.empty:
        # One index holds the URL, date, hash and row count of every cached response.
        index = raw / "netherlands/wp4" / f"pdok_{kind}_receipts.parquet"
        write_wp4_artifact(answered, index)
        summary["date"] = max(answered.date)
        summary["query_index"] = {
            "path": index.name,
            **file_receipt(index, PDOK_URL, len(answered), 1),
        }
    return points, summary


def _osm_kind(tags: dict) -> str | None:
    if tags.get("shop") == "supermarket":
        return "supermarket"
    specialties = tags.get("healthcare:speciality", "").split(";")
    if tags.get("healthcare") == "general_practice" or "general_practice" in specialties:
        return "gp"
    if (tags.get("amenity") == "doctors" or tags.get("healthcare") in {"doctor", "clinic"}) and (
        "huisarts" in tags.get("name", "").casefold()
    ):
        return "gp"
    return None


def osm_points(
    path: Path, geography: gpd.GeoDataFrame, hospital_addresses: pd.DataFrame
) -> tuple[pd.DataFrame, dict[tuple[str, str, str], shapely.Point], dict]:
    """Use explicit OSM tags and exact addresses from the verified local PBF."""
    expected = path.with_suffix(".pbf.md5").read_text().split()[0]
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "md5").hexdigest() != expected:
            raise ValueError("OSM PBF does not match Geofabrik's MD5")
    try:
        import osmium
    except ImportError as exc:
        raise ValueError("OSM extraction requires the optional osmium package") from exc
    hospital_keys = {
        _address_key(row.street, row.number, row.postcode)
        for row in hospital_addresses.itertuples(index=False)
    }
    postcodes = {key[2] for key in hospital_keys}
    candidates = {}
    node_records = []
    area_records = []
    wkb = osmium.geom.WKBFactory()
    with TemporaryDirectory() as tmp:
        require_wp4_space(Path(tmp), 64 * 1024**2)
        subset = Path(tmp) / "facilities.osm.pbf"
        processor = osmium.FileProcessor(path).with_filter(
            osmium.filter.KeyFilter(
                "shop",
                "healthcare",
                "healthcare:speciality",
                "amenity",
                "addr:postcode",
            )
        )
        with osmium.BackReferenceWriter(subset, path) as writer:
            for feature in processor:
                tags = feature.tags
                kind = _osm_kind(tags)
                if feature.is_node():
                    point = shapely.Point(feature.lon, feature.lat) if kind else None
                    if kind:
                        node_records.append(
                            (f"osm-node-{feature.id}", tags.get("name"), kind, point)
                        )
                    if tags.get("addr:postcode", "").replace(" ", "").upper() in postcodes:
                        key = _address_key(
                            tags.get("addr:street"),
                            tags.get("addr:housenumber"),
                            tags.get("addr:postcode"),
                        )
                        if key in hospital_keys:
                            candidates.setdefault(key, set()).add((feature.lon, feature.lat))
                elif kind and (feature.is_way() or tags.get("type") == "multipolygon"):
                    writer.add(feature)
        areas_only = (
            osmium.FileProcessor(subset)
            .with_areas()
            .with_filter(osmium.filter.EntityFilter(osmium.osm.AREA))
        )
        for area in areas_only:
            geometry = shapely.from_wkb(bytes.fromhex(wkb.create_multipolygon(area)))
            entity = "way" if area.from_way() else "relation"
            area_records.append(
                (
                    f"osm-{entity}-{area.orig_id()}",
                    area.tags.get("name"),
                    _osm_kind(area.tags),
                    geometry,
                )
            )
    columns = ["dest_id", "name", "kind", "geometry"]
    nodes = gpd.GeoDataFrame(node_records, columns=columns, geometry="geometry", crs=4326)
    areas = gpd.GeoDataFrame(area_records, columns=columns, geometry="geometry", crs=4326)
    areas = areas.loc[areas.kind.notna() & ~areas.geometry.is_empty].copy()
    # A mapped entrance and a same-kind tagged footprint can describe the same site.
    pairs = gpd.sjoin(
        nodes.loc[nodes.kind.notna()],
        areas[["kind", "geometry"]],
        predicate="within",
        on_attribute="kind",
    )
    areas = areas.loc[~areas.index.isin(pairs.index_right)]
    areas.geometry = areas.geometry.representative_point()
    facilities = pd.concat([nodes.loc[nodes.kind.notna()], areas], ignore_index=True)
    facilities["dest_type"] = facilities.kind
    facilities["source"] = "OpenStreetMap contributors / Geofabrik Netherlands (ODbL)"
    counts = facilities.kind.value_counts()
    if any(counts.get(kind, 0) < 100 for kind in ("gp", "supermarket")):
        raise ValueError(f"OSM facility row-count gate failed: {counts.to_dict()}")
    points = in_country_points(facilities, geography)
    fallback = {
        key: shapely.Point(*next(iter(coords)))
        for key, coords in candidates.items()
        if len(coords) == 1
    }
    receipt = file_receipt(path, OSM_URL, len(facilities), 200)
    receipt["geofabrik_md5"] = expected
    return points, fallback, receipt


# CBS establishment groupings differ from the jobs table for G/I, H/J and K/L.
ESTABLISHMENT_COLUMNS = {
    "A": "ALandbouwBosbouwEnVisserij_96",
    "B-F": "BFNijverheidEnEnergie_97",
    "G+I": "GIHandelEnHoreca_98",
    "H+J": "HJVervoerInformatieEnCommunicatie_99",
    "K-L": "KLFinancieleDienstenOnroerendGoed_100",
    "M-N": "MNZakelijkeDienstverlening_101",
    "O-Q": "OQOverheidOnderwijsEnZorg_102",
    "R-U": "RUCultuurRecreatieOverigeDiensten_103",
}
JOB_SECTORS = {
    "A": ("A",),
    "B-F": ("B-F",),
    "G+I": ("G", "I"),
    "H+J": ("H", "J"),
    "K-L": ("K", "L"),
    "M-N": ("M-N",),
    "O-Q": ("O-Q",),
    "R-U": ("R-U",),
}
_KNOWN_JOB_CODES = {
    "301000": "A",
    "300003": "B-F",
    "354200": "G",
    "383100": "H",
    "389100": "I",
    "391600": "J",
    "396300": "K",
    "402000": "L",
    "300010": "M-N",
    "300012": "O-Q",
}


def _municipal_jobs(frame: pd.DataFrame, dimension: pd.DataFrame) -> pd.DataFrame:
    codes = dimension.Key.str.strip()
    prefixes = dimension.Title.str.extract(r"^([A-U](?:\s*[-–]\s*[A-U])?)\s", expand=False)
    prefixes = prefixes.str.replace(r"[\s–]+", lambda m: "-" if "–" in m[0] else "", regex=True)
    by_code = dict(zip(codes, prefixes, strict=True)) | _KNOWN_JOB_CODES
    frame = frame.assign(
        gm_code=frame.RegioS.str.strip(),
        sector=frame.BedrijfstakkenBranchesSBI2008.str.strip().map(by_code),
        jobs=cbs_numeric(frame.BanenVanWerknemersInDecember_1) * 1_000,
    )
    sectors = {sector for group in JOB_SECTORS.values() for sector in group}
    frame = frame.loc[
        frame.gm_code.str.fullmatch(r"GM\d{4}", na=False)
        & frame.Perioden.str.strip().eq("2025JJ00")
        & frame.sector.isin(sectors)
    ]
    wide = frame.pivot(index="gm_code", columns="sector", values="jobs").reindex(
        columns=sorted(sectors)
    )
    if wide.empty or wide.isna().all().any():
        raise ValueError("CBS 83582NED does not cover all workplace-job sector groups")
    return pd.DataFrame(
        {
            key: wide[list(parts)].sum(axis=1, min_count=len(parts))
            for key, parts in JOB_SECTORS.items()
        }
    )


UNRECONCILED_SECTOR = (
    "Published buurt establishment counts exceed the gemeente total while a buurt is "
    "suppressed; the suppressed share is unknown, so this sector is not allocated here."
)


def allocate_jobs(
    geography: gpd.GeoDataFrame, establishments: pd.DataFrame, municipal_jobs: pd.DataFrame
) -> pd.DataFrame:
    """Share each gemeente's sector jobs over buurten by their published establishments.

    The denominator is the gemeente's own establishment count, so jobs belonging to
    suppressed buurten stay unallocated. A suppressed gemeente job sector adds
    nothing, which makes that weight a labelled lower bound.
    """
    establishments = establishments.copy()
    code = establishments.WijkenEnBuurten.str.strip()
    columns = list(ESTABLISHMENT_COLUMNS.values())
    gemeenten = establishments.loc[code.str.fullmatch(r"GM\d{4}", na=False), columns]
    gemeenten.index = code.loc[gemeenten.index]
    establishments["buurt_code"] = code
    buurten = establishments.loc[code.str.fullmatch(BUURT_CODE, na=False)]
    frame = geography.merge(
        buurten[["buurt_code", *columns]], on="buurt_code", how="left", validate="one_to_one"
    )
    allocated = pd.DataFrame(index=frame.index)
    unreconciled: list[dict[str, str]] = []
    for sector, label in ESTABLISHMENT_COLUMNS.items():
        count = cbs_numeric(frame[label])
        total = frame.gm_code.map(municipal_jobs[sector])
        published = frame.gm_code.map(cbs_numeric(gemeenten[label]))
        # CBS rounds counts, so buurten can add up to slightly more than the gemeente.
        summed = count.groupby(frame.gm_code).transform("sum")
        suppressed = count.isna().groupby(frame.gm_code).transform("any")
        # With a suppressed buurt and published buurten already over the gemeente total,
        # the suppressed share is unknowable: allocate none of the sector there.
        blocked = summed.gt(published) & published.notna() & suppressed
        for gm_code in sorted(frame.loc[blocked, "gm_code"].unique()):
            unreconciled.append({
                "gm_code": gm_code,
                "sector": sector,
                "reason": UNRECONCILED_SECTOR,
            })
        denominator = published.where(published.ge(summed) | published.isna(), summed)
        assigned = count.div(denominator.where(denominator.gt(0))).mul(total)
        allocated[sector] = assigned.mask(total.eq(0) & count.notna(), 0.0).mask(blocked)
    frame["weight"] = allocated.sum(axis=1, min_count=1)
    complete = frame.gm_code.map(municipal_jobs.notna().all(axis=1)).eq(True)
    complete &= ~frame.gm_code.isin({row["gm_code"] for row in unreconciled})
    label = "CBS 83582NED / 86165NED sector allocation (2025)"
    frame["source"] = np.where(complete, label, f"{label}; lower bound, suppressed job sector")
    frame = frame.loc[frame.weight.gt(0)].copy()
    # A representative interior point also works for coastal or concave buurten.
    rd = frame.to_crs(28992)
    centroid = rd.geometry.centroid
    inside = rd.geometry.covers(centroid)
    point = centroid.where(inside, rd.geometry.representative_point()).to_crs(4326)
    points = pd.DataFrame(
        frame.assign(
            lat=point.y,
            lon=point.x,
            dest_id="cbs-" + frame.buurt_code,
            area_id=frame.buurt_code,
            dest_type="jobs",
            name=frame.buurt_code,
        )[list(DEST_COLUMNS)]
    )
    points.attrs["unreconciled_sectors"] = unreconciled
    return points


def _build_jobs(raw: Path, *, download: bool, report: dict) -> pd.DataFrame:
    jobs, report["jobs_83582"] = wp4_statline(
        raw,
        "jobs_83582NED_2025",
        JOBS_URL,
        {"$filter": "Perioden eq '2025JJ00' and startswith(RegioS,'GM')"},
        3_000,
        download=download,
    )
    dimension, report["jobs_sbi_codes"] = wp4_statline(
        raw,
        "jobs_83582NED_sbi",
        JOBS_URL.rsplit("/", 1)[0] + "/BedrijfstakkenBranchesSBI2008",
        {},
        10,
        download=download,
    )
    establishments, report["establishments_86165"] = wp4_statline(
        raw,
        "establishments_86165NED_2025",
        KERNCIJFERS_TYPED,
        {"$select": ",".join(["ID", "WijkenEnBuurten", *ESTABLISHMENT_COLUMNS.values()])},
        12_000,
        download=download,
    )
    geography, rows = read_buurt_geometry(raw / "netherlands/WijkBuurtkaart_2025_v1.zip")
    report["buurt_geography_2025"] = file_receipt(
        raw / "netherlands/WijkBuurtkaart_2025_v1.zip",
        WIJKBUURT_2025_URL,
        rows,
        12_000,
    )
    municipal = _municipal_jobs(jobs, dimension)
    points = allocate_jobs(geography, establishments, municipal)
    current = municipal.reindex(sorted(geography.gm_code.unique()))
    published = float(current.sum().sum())
    report["jobs_allocation"] = {
        "url": JOBS_URL,
        "buurt_geography": "2025",
        "gemeenten": len(current),
        "gemeenten_with_suppressed_sector": int(current.isna().any(axis=1).sum()),
        "published_sector_jobs": round(published),
        "allocated_jobs": round(float(points.weight.sum())),
        "allocated_share": round(float(points.weight.sum()) / published, 4),
        "unreconciled_sectors": points.attrs.get("unreconciled_sectors", []),
        "buurten_labelled_lower_bound": int(points.source.str.contains("lower bound").sum()),
    }
    return points


def _record_source(
    report: dict, key: str, url: str, load: Callable[[], tuple[pd.DataFrame, dict]]
) -> pd.DataFrame | None:
    try:
        value, report[key] = load()
        return value
    except (
        OSError,
        ValueError,
        KeyError,
        requests.RequestException,
        zipfile.BadZipFile,
        pyogrio.errors.DataSourceError,
    ) as exc:
        report[key] = {"url": url, "rows": 0, "reason": str(exc)}
        return None


def build_wp4(raw: Path, processed: Path, *, download: bool = False) -> dict:
    """Build the source matrix and destination files and return coverage and provenance."""
    require_wp4_space(processed)
    path = raw / "netherlands/WijkBuurtkaart_2024_v2.zip"
    geography, rows = read_buurt_geometry(path)
    receipts = {"buurt_geography_2024": file_receipt(path, WIJKBUURT_2024_URL, rows, 12_000)}
    ses = raw / "netherlands/ses_woa_86092NED_2023.parquet"

    def wealth() -> tuple[pd.DataFrame, dict]:
        frame = load_wealth(ses)
        return frame, file_receipt(
            ses, SES_WOA_TYPED + "?$filter=Perioden%20eq%20%272023JJ00%27", len(frame), 12_000
        )

    loaders = {
        "d5": (SES_WOA_TYPED, wealth),
        "d9a": (HEALTH_URL, lambda: download_rivm_health(raw, download=download)),
        "d9c": (CRIME_URL, lambda: download_crime_47018ned(raw, download=download)),
        "d9d": (LEEFBAAROMETER_URL, lambda: download_leefbaarometer(raw, download=download)),
        "pm25": (EEA_RIMM_URLS["pm25"][0], lambda: load_rimm(raw, geography, "pm25")),
        "no2": (EEA_RIMM_URLS["no2"][0], lambda: load_rimm(raw, geography, "no2")),
        "d9e": (NABIJHEID_URL, lambda: download_nabijheid_86134ned(raw, download=download)),
        "dova": (
            DOVA_NETEX_URL,
            lambda: download_dova_concessions(raw, geography, download=download),
        ),
    }
    sources = {
        key: _record_source(receipts, key, url, load) for key, (url, load) in loaders.items()
    }
    matrix = join_wp4(geography, sources, receipts)
    write_wp4_artifact(matrix, processed / "wp4_buurt_sources.parquet")

    dest_raw = raw / "netherlands/destinations"
    hospitals = _record_source(
        receipts,
        "vzinfo",
        HOSPITAL_URL,
        lambda: wp4_file(
            raw / "netherlands" / HOSPITAL_FILE,
            HOSPITAL_URL,
            _read_hospitals,
            200,
            download=download,
        ),
    )
    fallback = None
    points = {}
    try:
        facilities, fallback, receipts["osm"] = osm_points(
            raw / "netherlands/osm/netherlands-latest.osm.pbf",
            geography,
            hospitals if hospitals is not None else pd.DataFrame(),
        )
        for kind in ("gp", "supermarket"):
            points[kind] = facilities.loc[facilities.dest_type.eq(kind)].reset_index(drop=True)
    except (OSError, ValueError, pyogrio.errors.DataSourceError) as exc:
        receipts["osm"] = {"url": OSM_URL, "rows": 0, "reason": str(exc)}

    schools = []
    for level, url in DUO_URLS.items():
        sites = _record_source(
            receipts,
            f"duo_{level}",
            url,
            partial(
                wp4_file,
                dest_raw / f"vestigingen{level}.csv",
                url,
                partial(_read_duo, level=level),
                4_000 if level == "bo" else 500,
                download=download,
            ),
        )
        if sites is not None:
            schools.append(sites)
    if schools:
        sites = pd.concat(schools, ignore_index=True)
        points["school"], receipts["school_geocoding"] = geocode_register(
            sites,
            "school",
            "DUO Open Onderwijsdata",
            raw,
            geography,
            download=download,
        )
    if hospitals is not None:
        points["hospital"], receipts["hospital_geocoding"] = geocode_register(
            hospitals,
            "hospital",
            "RIVM VZinfo hospital register (2026)",
            raw,
            geography,
            download=download,
            fallback=fallback,
        )
    try:
        points["jobs"] = _build_jobs(raw, download=download, report=receipts)
    except (OSError, ValueError, KeyError, requests.RequestException, zipfile.BadZipFile) as exc:
        receipts["jobs"] = {"url": JOBS_URL, "rows": 0, "reason": str(exc)}

    report = {"buurten": len(matrix), "sources": receipts, "destinations": {}}
    dependencies = {
        "jobs": ["jobs"],
        "school": ["duo_bo", "duo_vo", "school_geocoding"],
        "hospital": ["vzinfo", "hospital_geocoding"],
        "gp": ["osm"],
        "supermarket": ["osm"],
    }
    for kind in DEST_TYPES:
        frame = points.get(kind, empty_destinations())
        path = processed / f"destinations_{kind}.parquet"
        result = report["destinations"][kind] = {
            "rows": len(frame),
            "buurt_coverage": int(frame.area_id.nunique()),
        }
        if frame.empty:
            reasons = [
                receipts.get(dep, {}).get("reason") or receipts.get(dep, {}).get("error")
                for dep in dependencies[kind]
            ]
            result["reason"] = (
                "; ".join(reason for reason in reasons if reason)
                or "No validated in-country points"
            )
        if not frame.empty or not path.exists():
            write_wp4_artifact(frame, path)
    write_wp4_artifact(report, processed / "wp4_sources.json")
    return report


def download_wp4_inputs(raw: Path) -> dict:
    """Refresh every official WP-4 input in raw/ and write one receipt report.

    Each source is fetched again; a failure keeps its URL and reason and never
    stops the other sources. Nothing is written outside raw/netherlands.
    """
    require_wp4_space(raw)
    geography, _ = read_buurt_geometry(raw / "netherlands/WijkBuurtkaart_2024_v2.zip")
    receipts: dict = {}
    loaders = {
        "d9a": (HEALTH_URL, partial(download_rivm_health, raw)),
        "d9c": (CRIME_URL, partial(download_crime_47018ned, raw)),
        "d9e": (NABIJHEID_URL, partial(download_nabijheid_86134ned, raw)),
        "dova": (DOVA_NETEX_URL, partial(download_dova_concessions, raw, geography)),
    }
    for key, (url, load) in loaders.items():
        _record_source(receipts, key, url, load)
    try:
        points = _build_jobs(raw, download=True, report=receipts)
        receipts["jobs"] = {"rows": len(points), "buurt_coverage": int(points.area_id.nunique())}
    except (OSError, ValueError, KeyError, requests.RequestException, zipfile.BadZipFile) as exc:
        receipts["jobs"] = {"url": JOBS_URL, "rows": 0, "reason": str(exc)}
    dest_raw = raw / "netherlands/destinations"
    schools = [
        _record_source(
            receipts,
            f"duo_{level}",
            url,
            partial(
                wp4_file,
                dest_raw / f"vestigingen{level}.csv",
                url,
                partial(_read_duo, level=level),
                4_000 if level == "bo" else 500,
                download=True,
            ),
        )
        for level, url in DUO_URLS.items()
    ]
    schools = [sites for sites in schools if sites is not None]
    if schools:
        _, receipts["school_geocoding"] = geocode_register(
            pd.concat(schools, ignore_index=True),
            "school",
            "DUO Open Onderwijsdata",
            raw,
            geography,
            download=True,
        )
    hospitals = _record_source(
        receipts,
        "vzinfo",
        HOSPITAL_URL,
        partial(
            wp4_file,
            raw / "netherlands" / HOSPITAL_FILE,
            HOSPITAL_URL,
            _read_hospitals,
            200,
            download=True,
        ),
    )
    if hospitals is not None:
        _, receipts["hospital_geocoding"] = geocode_register(
            hospitals,
            "hospital",
            "RIVM VZinfo hospital register (2026)",
            raw,
            geography,
            download=True,
        )
    write_wp4_artifact(receipts, raw / "netherlands/wp4/wp4_download_report.json")
    return receipts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=data_dir())
    parser.add_argument(
        "--download", action="store_true", help="Refresh every official snapshot before building"
    )
    parser.add_argument(
        "--download-only",
        action="store_true",
        help="Refresh the official WP-4 inputs and their receipts; build nothing",
    )
    args = parser.parse_args()
    if args.download_only:
        receipts = download_wp4_inputs(args.data_dir / "raw")
        for key, receipt in receipts.items():
            print(key, receipt.get("rows"), receipt.get("reason") or receipt.get("sha256", ""))
        return
    report = build_wp4(
        args.data_dir / "raw", args.data_dir / "processed/netherlands", download=args.download
    )
    print(f"{report['buurten']:,} buurten")
    for kind, result in report["destinations"].items():
        print(kind, result)


if __name__ == "__main__":
    main()
