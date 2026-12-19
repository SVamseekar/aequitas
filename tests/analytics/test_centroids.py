"""Join ONS centroids to pack demographics without inventing rural flags."""

from pathlib import Path

import pandas as pd
import pytest

from aequitas.analytics.centroids import (
    CENTROID_VINTAGE,
    filter_centroids_for_studio,
    write_centroids_parquet,
)


def test_write_and_join_tiny_fixture(tmp_path: Path) -> None:
    raw = pd.DataFrame(
        [
            {"LSOA21CD": "E01000011", "LAT": 52.35, "LONG": -2.45},
            {"LSOA21CD": "E01000012", "LAT": 52.48, "LONG": -1.90},
            {"LSOA21CD": "W01000001", "LAT": 51.5, "LONG": -3.2},
        ]
    )
    path = write_centroids_parquet(raw, tmp_path, source_url="https://example.test/ons")
    pts = pd.read_parquet(path)
    assert set(pts["lsoa_code"]) == {"E01000011", "E01000012"}
    demo = pd.DataFrame(
        [
            {
                "lsoa_cd": "E01000011",
                "lsoa_nm": "A",
                "population": 100,
                "imd_decile": 1,
                "region": "West Midlands",
                "urban_rural": "Rural",
            },
            {
                "lsoa_cd": "E01000012",
                "lsoa_nm": "B",
                "population": 200,
                "imd_decile": 9,
                "region": "West Midlands",
                "urban_rural": "Urban",
            },
        ]
    )
    rural = filter_centroids_for_studio(demo, pts, region="E12000005", urban_rural="rural")
    assert len(rural) == 1
    assert rural.iloc[0]["area"] == "E01000011"
    assert rural["imd_decile"].tolist() == [1]
    assert "imd_decile_reason" not in rural
    assert "2021" in CENTROID_VINTAGE


@pytest.mark.parametrize(
    ("code_col", "code", "decile_col", "reason"),
    [
        ("sa_code", "267001001", "hp_decile", "No Pobal HP match."),
        ("buurt_code", "BU03630001", "ses_decile", "No SES-WOA score."),
        ("iris_code", "750560101", "fedi_decile", "No F-EDI rank."),
    ],
    ids=["ireland", "netherlands", "france"],
)
def test_filter_centroids_preserves_matching_decile_reason(
    code_col: str, code: str, decile_col: str, reason: str,
) -> None:
    pts = pd.DataFrame([{"area": code, "lat": 50.0, "lon": 1.0}])
    demo = pd.DataFrame([{
        code_col: code, "population": 100, decile_col: pd.NA,
        f"{decile_col}_reason": reason, "imd_decile_reason": "Unrelated reason.",
    }])
    out = filter_centroids_for_studio(demo, pts, region="all", urban_rural="all")
    assert pd.isna(out.at[0, "imd_decile"])
    assert out.at[0, "imd_decile_reason"] == reason
    assert f"{decile_col}_reason" not in out


def test_filter_centroids_preserves_null_decile_as_na() -> None:
    pts = pd.DataFrame(
        [
            {"lsoa_code": "E01000001", "lat": 52.35, "lon": -2.45},
            {"lsoa_code": "BU03630001", "lat": 52.37, "lon": 4.90},
            {"lsoa_code": "267001001", "lat": 53.34, "lon": -6.26},
            {"lsoa_code": "750560101", "lat": 48.85, "lon": 2.35},
        ]
    )
    en = pd.DataFrame(
        [{"lsoa_cd": "E01000001", "lsoa_nm": "A", "population": 100, "imd_decile": None}]
    )
    nl = pd.DataFrame(
        [{"buurt_code": "BU03630001", "name": "B", "population": 200, "ses_decile": pd.NA}]
    )
    ie = pd.DataFrame(
        [{"sa_code": "267001001", "name": "C", "population": 150, "hp_decile": float("nan")}]
    )
    fr_no_col = pd.DataFrame(
        [{"iris_code": "750560101", "name": "D", "population": 300}]
    )
    for demo in (en, nl, ie, fr_no_col):
        out = filter_centroids_for_studio(demo, pts, region="all", urban_rural="all")
        assert len(out) == 1
        assert str(out["imd_decile"].dtype) == "Int64"
        assert pd.isna(out["imd_decile"].iloc[0])
        assert not (out["imd_decile"] == 0).any()
        assert "imd_decile_reason" not in out


def test_filter_centroids_distinguishes_missing_population_from_zero() -> None:
    pts = pd.DataFrame({"area": ["a", "b"], "lat": [53.3, 53.4], "lon": [-6.2, -6.2]})
    demo = pd.DataFrame({"sa_code": ["a", "b"], "population": [None, 0], "hp_decile": [1, 2]})
    out = filter_centroids_for_studio(demo, pts, region="all", urban_rural="all")
    assert pd.isna(out.at[0, "pop"])
    assert out.at[1, "pop"] == 0
