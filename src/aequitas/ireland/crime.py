"""CSO recorded incidents apportioned using official Garda sub-district polygons."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
from loguru import logger

CRIME_YEAR = 2022
_GARDA_FIELDS = ["stn_code", "sub_dstric", "sub_distri", "division"]
_OFFENCES = {f"{code:02}" for code in range(3, 17)}
# Reviewed spellings and bilingual place names in the two official lists.
_STATION_ALIASES = {
    "11101": "Bailieborough",
    "11206": "Killashandra",
    "11303": "Castleblaney",
    "11401": "Arvagh",
    "12104": "Donegal",
    "12303": "Castlefinn",
    "12401": "Creeslough",
    "12402": "Falcarragh",
    "12404": "Dunfanaghy",
    "12410": "Rathmullan",
    "12501": "Burtonport",
    "12503": "Carrick",
    "12504": "Dungloe",
    "12507": "Ardara",
    "13109": "Tobercurry",
    "21108": "Scarriff",
    "21206": "Killadysert",
    "22104": "Belmullet",
    "23201": "Maum",
    "23204": "Roundstone",
    "23207": "Recess",
    "23306": "Loughgeorge",
    "23601": "Carraroe",
    "23602": "Spidéal",
    "23603": "Salthill",
    "23604": "Kilronan",
    "23605": "Inverin",
    "23607": "Moycullen",
    "24105": "Rooskey",
    "24201": "Ballaghaderreen",
    "24401": "Keenagh",
    "24506": "Taghmaconnell",
    "32207": "Rathcormack",
    "32304": "Glantane",
    "33209": "Kealkill",
    "33501": "Ballingeary",
    "34101": "Waterville",
    "34201": "Ballybunnion",
    "34206": "Knocknagashel",
    "34305": "Ballyferriter",
    "35107": "Hospital",
    "35205": "Mayorstone",
    "35308": "Dromcolliher",
    "41205": "Ballylynan",
    "41214": "Stradbally",
    "41302": "Clonbulloge",
    "42201": "Athboy",
    "42203": "Kells",
    "42407": "Glassan",
    "54105": "Ballymacarbry",
    "63202": "Airport",
}
# Same English names in distinct divisions. Garda stn_code is distinct from the CSO station key.
_GARDA_CODES = {
    "12408": "6540D",  # Milford, Donegal
    "14301": "2076A",  # Blackrock, Louth
    "21203": "5172A",  # Corofin, Clare
    "22605": "6171K",  # Newport, Mayo
    "23301": "5242F",  # CSO Aran More, Garda Oranmore
    "23803": "5806H",  # Corofin, Galway
    "31104": "3908L",  # Blackrock, Cork
    "31105": "3902M",  # Bridewell, Cork
    "32307": "4174B",  # Milford, Cork
    "51308": "5132B",  # Newport, Tipperary
    "62101": "1870H",  # Bridewell, Dublin
    "65101": "1970D",  # Blackrock, Dublin
}


def read_cja11(path: Path) -> pd.DataFrame:
    fields = [
        "STATISTIC",
        "TLIST(A1)",
        "C03037V05454",
        "Garda Station",
        "C02480V03003",
        "UNIT",
        "VALUE",
    ]
    counts = pd.read_csv(path, usecols=fields, dtype=str)
    counts = counts.loc[
        counts["TLIST(A1)"].eq(str(CRIME_YEAR)) & counts["STATISTIC"].eq("CJA11C01")
    ].copy()
    codes = counts["C02480V03003"].str.zfill(2)
    counts = counts.loc[codes.isin(_OFFENCES)].rename(
        columns={
            "C03037V05454": "station_id",
            "Garda Station": "station",
            "VALUE": "incidents",
        }
    )
    counts["offence"] = codes
    if (
        counts.empty
        or not counts["UNIT"].eq("Number").all()
        or counts.duplicated(["station_id", "offence"]).any()
    ):
        raise ValueError(f"Invalid CSO CJA11 {CRIME_YEAR} offence counts")
    values = pd.to_numeric(counts["incidents"], errors="coerce")
    counts["incidents"] = values.where(np.isfinite(values) & values.ge(0) & values.mod(1).eq(0))
    by_station = counts.groupby(["station_id", "station"], sort=False)["incidents"]
    return by_station.sum(min_count=len(_OFFENCES)).reset_index()


def read_garda_districts(path: Path) -> gpd.GeoDataFrame:
    districts = gpd.read_file(path, columns=_GARDA_FIELDS)
    if (
        not set(_GARDA_FIELDS).issubset(districts)
        or districts.crs is None
        or districts.empty
        or not districts.geometry.geom_type.isin(["Polygon", "MultiPolygon"]).all()
        or districts["stn_code"].isna().any()
        or not districts["stn_code"].is_unique
    ):
        raise ValueError("Invalid Garda sub-district boundary schema")
    return districts


def _name_key(value: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", value.casefold()).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", ascii_name)


def join_station_counts(districts: gpd.GeoDataFrame, counts: pd.DataFrame) -> gpd.GeoDataFrame:
    names = defaultdict(set)
    for row in districts.itertuples():
        for name in (row.sub_dstric, row.sub_distri):
            if isinstance(name, str) and _name_key(name):
                names[_name_key(name)].add(row.stn_code)

    # Resolve a duplicate name only when the official division uniquely identifies it.
    divisions = districts.set_index("stn_code")["division"].fillna("").map(_name_key)
    station_codes = set(divisions.index)
    matches = defaultdict(list)
    # Fail loudly if any CJA11 row failed to match or collided onto a shared district.
    unmatched: list[tuple[str, str]] = []
    for row in counts.itertuples():
        station, _, division = row.station.partition(", ")
        name = _STATION_ALIASES.get(row.station_id, station)
        explicit = _GARDA_CODES.get(row.station_id)
        candidates = {explicit} & station_codes if explicit else names[_name_key(name)]
        if len(candidates) > 1:
            division = _name_key(division.split(" Division")[0])
            candidates = {code for code in candidates if divisions[code] == division}
        if len(candidates) == 1:
            matches[next(iter(candidates))].append(row.incidents)
        else:
            unmatched.append((str(row.station_id), str(row.station)))
    collisions = {code: values for code, values in matches.items() if len(values) > 1}
    incidents = {code: values[0] for code, values in matches.items() if len(values) == 1}
    if unmatched or collisions or len(incidents) < len(counts):
        raise ValueError(
            f"CJA11 to Garda sub-district match incomplete ({len(incidents)}/{len(counts)}): "
            f"unmatched={unmatched[:5]}, collisions={list(collisions)[:5]}"
        )
    out = districts.assign(incidents=districts["stn_code"].map(incidents))
    logger.info(
        "Garda catchments with complete CJA11 counts: {}/{}",
        out["incidents"].notna().sum(),
        len(out),
    )
    return out


def attach_garda_crime(
    areas: pd.DataFrame, boundaries: gpd.GeoDataFrame, districts: gpd.GeoDataFrame
) -> pd.DataFrame:
    """Distribute each catchment count using census populations split by polygon overlap.

    Vintage handling: CSO CJA11 (2022) station counts are joined onto 2026 Garda
    sub-district polygons (Generalised 20 m), then apportioned onto 2022 CSO Small
    Areas. Boundary generalisation and 3 uncounted 2026 districts leave minor
    unmatched/coastal slivers; we keep Small Areas mostly inside counted districts
    (known overlap >= 50% and total overlap <= 101%) and normalise
    population x overlap weights within each counted district across those kept
    Small Areas so each district's offence total is conserved without silent drops.
    """
    out = areas.drop(columns=["allocated_incidents", "crime_per_1k"], errors="ignore").copy()
    population = out.set_index("sa_code")["saps_population"]
    # ITM projected in metres. make_valid handles self-crossing generalised boundaries.
    sa = boundaries[boundaries["sa_code"].isin(population.index)].to_crs(2157)
    sa_geom = shapely.make_valid(sa.geometry.to_numpy())
    gd_geom = shapely.make_valid(districts.to_crs(2157).geometry.to_numpy())
    sa_ix, gd_ix = shapely.STRtree(gd_geom).query(sa_geom, predicate="intersects")
    intersection = shapely.area(shapely.intersection(sa_geom[sa_ix], gd_geom[gd_ix]))
    sa_codes = sa["sa_code"].to_numpy()[sa_ix]
    pairs = pd.DataFrame(
        {
            "sa_code": sa_codes,
            "district": gd_ix,
            "area": intersection,
            "area_fraction": intersection / shapely.area(sa_geom)[sa_ix],
            "population": population.reindex(sa_codes).to_numpy(dtype=float, na_value=np.nan),
            "incidents": districts["incidents"].to_numpy(dtype=float, na_value=np.nan)[gd_ix],
        }
    )
    pairs = pairs.loc[pairs["area"].gt(0)].copy()
    if pairs.empty:
        kept = pairs.copy()
    else:
        known = (
            pairs["area_fraction"]
            .where(pairs["incidents"].notna(), 0.0)
            .groupby(pairs["sa_code"])
            .sum()
        )
        coverage = pairs.groupby("sa_code")["area_fraction"].sum()
        # Keep SAs mostly inside counted Garda sub-districts (e.g. 98% inside or coastal slivers)
        # and normalise weights only among kept SAs so each counted district conserves its total.
        supported = known.index[known.ge(0.5) & coverage.le(1.01)]
        kept = pairs.loc[pairs["sa_code"].isin(supported) & pairs["incidents"].notna()].copy()
        kept["split_population"] = kept["population"] * kept["area_fraction"]

        grouped = kept.groupby("district")
        district_pop = grouped["split_population"].transform("sum")
        complete_pop = (
            grouped["population"].transform("count").eq(grouped["population"].transform("size"))
        )
        kept["allocated"] = (
            kept["incidents"]
            * kept["split_population"]
            / district_pop.where(complete_pop & district_pop.gt(0))
        )

    counted_ix = np.flatnonzero(districts["incidents"].notna().to_numpy())
    if len(counted_ix):
        d_inc = districts["incidents"].to_numpy(dtype=float)[counted_ix]
        alloc_sum = (
            kept.groupby("district")["allocated"].sum(min_count=1)
            if not kept.empty
            else pd.Series(dtype=float)
        )
        null_pop_counts = (
            kept["population"].isna().groupby(kept["district"]).sum()
            if not kept.empty
            else pd.Series(dtype=int)
        )
        for d_id, inc in zip(counted_ix, d_inc, strict=True):
            if inc > 0:
                got = alloc_sum.get(d_id, np.nan)
                if not np.isfinite(got) or not np.isclose(got, inc, rtol=1e-6, atol=1e-6):
                    n_null = int(null_pop_counts.get(d_id, 0))
                    reason = f" ({n_null} kept SA(s) with null population)" if n_null else ""
                    raise ValueError(
                        f"Garda district {d_id} offence total not conserved: expected {inc}, got {got}{reason}"
                    )

    if kept.empty:
        out["allocated_incidents"] = np.nan
        out["crime_per_1k"] = np.nan
        return out

    allocated = kept.groupby("sa_code")["allocated"].sum(min_count=1)
    out["allocated_incidents"] = out["sa_code"].map(allocated)
    out["crime_per_1k"] = (
        1000
        * out["allocated_incidents"]
        / out["saps_population"].where(out["saps_population"].gt(0))
    )
    return out
