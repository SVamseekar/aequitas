from pathlib import Path

import pandas as pd
import pytest

from aequitas.ireland.saps import attach_saps_theme_shares
from aequitas.ireland.sections import CATALOGUE, REPLACE, SAME, catalogue_counts


def test_catalogue_after_saps_recheck() -> None:
    c = catalogue_counts()
    assert c["same"] == 43
    assert c["replace"] == 12
    assert c["omit"] == 0
    assert c["answers"] == 55
    assert CATALOGUE["d2_coverage_unemployment"] == SAME
    assert CATALOGUE["d3_coverage_car"] == SAME
    assert CATALOGUE["d4_coverage_elderly"] == SAME
    assert CATALOGUE["d5_coverage_income"] == SAME
    assert CATALOGUE["f3_ethnic_access"] == SAME
    assert CATALOGUE["d9a_health_access"] == SAME
    assert CATALOGUE["j2_bcr"] == REPLACE


@pytest.mark.requires_data
def test_attach_saps_theme_shares_from_disk() -> None:
    path = Path("data/raw/ireland/saps_2022.csv")
    if not path.exists():
        return
    areas = pd.DataFrame({"sa_code": ["missing"]})
    # use one real GUID from the file
    head = pd.read_csv(path, usecols=["GUID"], nrows=3)
    areas = pd.DataFrame({"sa_code": head["GUID"].astype(str).tolist()})
    out = attach_saps_theme_shares(areas, path)
    assert out["unemp_rate"].notna().any()
    assert out["no_car_share"].notna().any()
    assert out["elderly_share"].notna().any()
    assert out["eth_total"].notna().any()
    assert out["eth_white_irish"].notna().any()
    assert (out["unemp_rate"] <= 1).all()


def test_saps_uses_unemployed_counts_and_preserves_missing_components(tmp_path: Path) -> None:
    path = tmp_path / "saps.csv"
    pd.DataFrame(
        {
            "GUID": ["ONE", "TWO"],
            "T1_1AGETT": [100, 80],
            "T8_1_ST": [50, 50],
            "T8_1_STUT": [2, None],
            "T8_1_LTUT": [3, 3],
            "T8_1_TT": [50, 50],
            "T12_3_BT": [2, 1],
            "T12_3_VBT": [1, 0],
            "T12_3_TT": [100, 80],
            "T6_3_RLAH": [2, 1],
            "T6_3_RVCHBH": [3, 1],
            "T6_3_RPLH": [4, 0],
            "T6_3_TH": [30, 0],
            "T6_4_1RH": [1, 1],
            "T6_4_2RH": [2, 1],
            "T6_4_TH": [30, 20],
            "T6_4_1RP": [1, 2],
            "T6_4_2RP": [5, 5],
            **{f"T6_4_{rooms}RH": [0, 0] for rooms in range(3, 8)},
            **{f"T6_4_{rooms}RP": [0, 0] for rooms in range(3, 8)},
            "T6_5_NCH": [0, 2],
            "T6_5_T": [30, 20],
            "T2_2WI": [60, 50],
            "T2_2NS": [10, 10],
            "T2_2T": [100, 80],
        }
    ).to_csv(path, index=False)
    result = attach_saps_theme_shares(pd.DataFrame({"sa_code": ["one", "two", "missing"]}), path)
    assert result["unemp_rate"].iloc[0] == 0.10
    assert result["unemp_rate"].iloc[1:].isna().all()
    assert result["bad_health_share"].iloc[0] == 0.03
    assert result["renter_share"].iloc[0] == 0.30
    assert pd.isna(result["renter_share"].iloc[1])
    assert result["small_dwelling_share"].iloc[0] == 0.10
    assert result["persons_per_room"].iloc[0] == 6 / 5
    assert result["no_central_heat_share"].iloc[0] == 0
    assert result["non_white_irish_share"].iloc[0] == 30 / 90
    assert result.drop(columns="sa_code").iloc[2].isna().all()
