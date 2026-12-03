"""CSO Census 2022 Small Area Population Statistics by Small Area GUID."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
from loguru import logger

from aequitas.core.datastore import data_dir

_ELDERLY = (
    "T1_1AGE65_69T",
    "T1_1AGE70_74T",
    "T1_1AGE75_79T",
    "T1_1AGE80_84T",
    "T1_1AGEGE_85T",
)
# Census 2022 Theme 2 ethnic/cultural background, usually resident, total.
# Counts stay null when GUID does not match — never filled with 0.
_ETHNIC = (
    ("T2_2WI", "eth_white_irish"),
    ("T2_2WIT", "eth_traveller"),
    ("T2_2OW", "eth_other_white"),
    ("T2_2BBI", "eth_black"),
    ("T2_2AAI", "eth_asian"),
    ("T2_2OTH", "eth_other"),
)
# The Theme 8 denominator is all persons aged 15+ in the principal-status table.
_SHARES = {
    "unemp_rate": (("T8_1_STUT", "T8_1_LTUT"), "T8_1_TT"),
    "no_car_share": (("T15_1_NC",), "T15_1_TC"),
    "elderly_share": (_ELDERLY, "T1_1AGETT"),
    "bad_health_share": (("T12_3_BT", "T12_3_VBT"), "T12_3_TT"),
    "disability_share": (("T12_1_T",), "T1_1AGETT"),
    "renter_share": (("T6_3_RLAH", "T6_3_RVCHBH", "T6_3_RPLH"), "T6_3_TH"),
    "small_dwelling_share": (("T6_4_1RH", "T6_4_2RH"), "T6_4_TH"),
    "no_central_heat_share": (("T6_5_NCH",), "T6_5_T"),
}
_ROOM_HOUSEHOLDS = tuple(f"T6_4_{rooms}RH" for rooms in range(1, 8))
_ROOM_PEOPLE = tuple(f"T6_4_{rooms}RP" for rooms in range(1, 8))
_COUNTS = (*_ETHNIC, ("T2_2T", "eth_total"), ("T1_1AGETT", "saps_population"))
SAPS_FIELDS = {
    *[col for nums, den in _SHARES.values() for col in (*nums, den)],
    *[src for src, _ in _COUNTS],
    "T2_2NS",
    *_ROOM_HOUSEHOLDS,
    *_ROOM_PEOPLE,
}
SAPS_OUTPUTS = (*_SHARES, *(dst for _, dst in _COUNTS), "non_white_irish_share", "persons_per_room")


def default_saps_path(project_root: Path) -> Path:
    return data_dir(project_root) / "raw" / "ireland" / "saps_2022.csv"


def _read_saps(path: Path) -> pd.DataFrame:
    wanted = SAPS_FIELDS | {"GUID", "SA_GUID_2022"}
    sap = pd.read_csv(path, usecols=lambda col: col.upper() in wanted)
    sap.columns = sap.columns.str.upper()
    key = "GUID" if "GUID" in sap else "SA_GUID_2022"
    if key not in sap:
        raise ValueError("SAPS is missing its Small Area GUID")
    sap["key"] = sap.pop(key).astype("string").str.strip().str.lower()
    return sap.loc[sap["key"].ne("ie0")].drop(columns="SA_GUID_2022", errors="ignore")


def validate_saps(path: Path) -> None:
    sap = _read_saps(path)
    if (
        SAPS_FIELDS - set(sap)
        or len(sap) != 18_919
        or not sap["key"].is_unique
        or sap["key"].isna().any()
    ):
        raise ValueError("Expected the complete 18,919-area CSO SAPS 2022 schema")
    if not pd.to_numeric(sap["T1_1AGETT"], errors="coerce").ge(0).all():
        raise ValueError("Invalid SAPS population counts")


def _share(num: pd.Series, den: pd.Series) -> pd.Series:
    return num.where(num.between(0, den)) / den.where(den.gt(0))


def attach_saps_theme_shares(areas: pd.DataFrame, saps_path: Path) -> pd.DataFrame:
    """Attach census measures. Missing GUIDs and incomplete count sets stay null."""
    if not saps_path.is_file():
        logger.warning("CSO SAPS unavailable at {}", saps_path)
        return areas.drop(columns=list(SAPS_OUTPUTS), errors="ignore")
    sap = _read_saps(saps_path).set_index("key", verify_integrity=True)
    counts = sap.apply(pd.to_numeric, errors="coerce")
    counts = counts.where(counts.ge(0))
    measures = pd.DataFrame(index=counts.index)
    for target, (numerators, denominator) in _SHARES.items():
        if set((*numerators, denominator)).issubset(counts):
            num = counts[list(numerators)].sum(axis=1, min_count=len(numerators))
            measures[target] = _share(num, counts[denominator])
    # 8+ rooms is open-ended, so the occupancy ratio uses dwellings with 1–7 rooms.
    if set((*_ROOM_HOUSEHOLDS, *_ROOM_PEOPLE)).issubset(counts):
        rooms = counts[list(_ROOM_HOUSEHOLDS)].mul(range(1, 8), axis=1).sum(axis=1, min_count=7)
        people = counts[list(_ROOM_PEOPLE)].sum(axis=1, min_count=7)
        measures["persons_per_room"] = people / rooms.where(rooms.gt(0))
    for source, target in _COUNTS:
        if source in counts:
            measures[target] = counts[source]
    if {"T2_2T", "T2_2WI", "T2_2NS"}.issubset(counts):
        stated = counts["T2_2T"] - counts["T2_2NS"]
        measures["non_white_irish_share"] = _share(stated - counts["T2_2WI"], stated)

    out = areas.drop(columns=list(SAPS_OUTPUTS), errors="ignore").copy()
    keys = out["sa_code"].astype("string").str.strip().str.lower()
    for col in measures:
        out[col] = keys.map(measures[col])
    return out
