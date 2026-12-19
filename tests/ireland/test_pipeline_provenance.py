from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest
from scipy.stats import pearsonr

from aequitas.api.services.score import load_section_stats, score_for_filter
from aequitas.core.config import PipelineConfig
from aequitas.ireland.bands import write_ireland_bands
from aequitas.ireland.constants import POBAL_HP_2022_CKAN_DUMP
from aequitas.ireland.demographics import attach_pobal_sa, load_ie1_areas
from aequitas.ireland.download import POBAL_SA_QUERY
from aequitas.ireland.pipeline import _attach_population, _deprivation_vintage, _merge_hp
from aequitas.ireland.process import build_ireland_areas, write_processed
from aequitas.ireland.sections import precompute_ireland
from aequitas.ireland.warehouse import build_ireland_warehouse, rewrite_ireland_section_results

_SA_NOTE = "Pobal HP 2022 Small Area relative index joined via CSO SA_PUB2022."
_SA_MISSING = "No Pobal HP 2022 Small Area score matched via CSO SA_PUB2022."
_ED_NOTE = "Pobal HP 2022 ED relative index fallback joined via CSO ED_ID_STR."
_ED_MISSING = "No Pobal HP 2022 ED score matched this CSO ED_ID_STR."
_SOURCE_UNAVAILABLE = "Pobal HP 2022 source is unavailable."


def test_deprivation_vintage_keeps_geography_population_and_hp_notes(tmp_path: Path) -> None:
    areas = pd.DataFrame({"sa_code": ["one"], "ed_code": ["001001"]})
    geography_note = "CSO SA 2022 polygons not downloaded — county aggregates only"
    areas.attrs["hole"] = geography_note
    saps = tmp_path / "saps.csv"
    saps.write_text("GUID,T1_1AGETT\none,200\n", encoding="utf-8")
    populated = _attach_population(areas, saps)
    assert populated.attrs["hole"] == geography_note

    missing_population = _attach_population(areas, None)
    hp = pd.DataFrame({"ed_code": ["001001"], "hp_relative": [-1.5], "hp_decile": [4]})
    joined = _merge_hp(missing_population, hp)
    pop_note = "SAPS missing — population left null"
    assert joined.attrs["pop_note"] == pop_note
    assert joined.attrs["hole"] == geography_note

    # The final frame may only carry the newer HP attributes after enrichment.
    built = pd.DataFrame()
    built.attrs.update(hp_join=_ED_NOTE, hp_url=POBAL_HP_2022_CKAN_DUMP, hole=geography_note)
    assert _deprivation_vintage(built, joined) == {
        "hole": "\n".join([geography_note, pop_note, _ED_NOTE]),
        "hp": POBAL_HP_2022_CKAN_DUMP,
    }


@pytest.fixture
def ed_areas() -> pd.DataFrame:
    areas = pd.DataFrame({
        "sa_code": ["a", "b"],
        "sa_pub": ["001001001", "001001002"],
        "ed_code": ["001001", "001001"],
        "lat": [53.3, 53.4],
        "lon": [-6.2, -6.3],
        "population": [200, 300],
    })
    hp = pd.DataFrame({"ed_code": ["001001"], "hp_relative": [-1.5], "hp_decile": [4]})
    return build_ireland_areas(areas=_merge_hp(areas, hp), stops=pd.DataFrame())


def test_small_area_source_takes_precedence_over_the_ed_join(ed_areas: pd.DataFrame) -> None:
    scores = pd.Series([-9.25], index=["001001001"])
    built = attach_pobal_sa(ed_areas, scores)
    assert _deprivation_vintage(built) == {"hole": _SA_NOTE, "hp": POBAL_SA_QUERY}
    assert built["hp_note"].tolist() == [_SA_NOTE, _SA_MISSING]
    assert built["hp_url"].iloc[0] == POBAL_SA_QUERY
    assert pd.isna(built["hp_url"].iloc[1])
    assert built["hp_relative"].iloc[0] == -9.25
    assert pd.isna(built["hp_relative"].iloc[1])
    assert built["hp_relative_reason"].iloc[1] == _SA_MISSING
    assert built["hp_decile_reason"].iloc[0].startswith("A Pobal HP decile could not be calculated")


@pytest.mark.parametrize("key", ["999999999", "001001001"], ids=["unmatched", "matched-null"])
def test_zero_small_area_scores_clear_overwritten_ed_provenance(
    ed_areas: pd.DataFrame, key: str,
) -> None:
    score = -9.25 if key == "999999999" else float("nan")
    built = attach_pobal_sa(ed_areas, pd.Series([score], index=[key]))

    assert "ie1_pobal_grain" not in built.attrs
    assert _deprivation_vintage(built) == {"hole": _SA_MISSING, "hp": None}
    assert built["hp_note"].tolist() == [_SA_MISSING, _SA_MISSING]
    columns = ["hp_url", "hp_relative", "hp_decile", "imd_score", "imd_decile"]
    assert built[columns].isna().all().all()


def test_ireland_briefing_cites_the_no_match_reason(ed_areas: pd.DataFrame) -> None:
    built = attach_pobal_sa(ed_areas, pd.Series([-9.25], index=["999999999"]))

    narratives = {
        row["section_id"]: row["narrative"]
        for row in precompute_ireland(built)
        if row["region"] == "all" and row["urban_rural"] == "all"
    }
    assert _SA_MISSING in narratives["a3_walking_distance"]
    assert _SA_MISSING in narratives["d1_coverage_deprivation"]


@pytest.mark.parametrize(
    ("sa_scores", "note", "url"),
    [
        ([-9.25, 0.0], _SA_NOTE, POBAL_SA_QUERY),
        (None, _ED_NOTE, POBAL_HP_2022_CKAN_DUMP),
        ([float("nan"), float("nan")], _SA_MISSING, None),
    ],
    ids=["small-area", "retained-ed", "no-scores"],
)
def test_ireland_writers_serialize_matching_deprivation_provenance(
    ed_areas: pd.DataFrame,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sa_scores: list[float] | None,
    note: str,
    url: str | None,
) -> None:
    built = ed_areas
    if sa_scores is not None:
        built = attach_pobal_sa(ed_areas, pd.Series(sa_scores, index=ed_areas["sa_pub"]))
    vintages = _deprivation_vintage(built)
    assert vintages == {"hole": note, "hp": url}
    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(tmp_path))
    cfg = PipelineConfig(project_root=tmp_path)
    paths = write_processed(built, cfg.processed_dir)
    bands = write_ireland_bands(cfg)
    assert bands is not None
    for path in (*paths.values(), bands):
        frame = pd.read_parquet(path)
        assert frame.attrs["hp_join"] == note
        assert frame.attrs["hp_url"] == url
        assert frame["hp_note"].tolist() == [note, note]
        expected_urls = pd.Series(url, index=frame.index, name="hp_url", dtype="string")
        pd.testing.assert_series_equal(frame["hp_url"], expected_urls)
        if sa_scores is not None and url is not None:
            rank = "hp_decile" if "hp_decile" in frame else "imd_decile"
            assert frame[rank].tolist() == [1, 10]
            if "hp_relative" in frame:
                assert frame["hp_relative"].to_numpy().tobytes() == np.array(sa_scores).tobytes()

    monkeypatch.setattr("aequitas.ireland.warehouse.precompute_ireland", lambda *_: [
        {"region": "all", "urban_rural": "all", "section_id": "f1_gini", "stats": {},
         "chart_data": {}, "narrative": ""},
    ])
    dest = build_ireland_warehouse(built, tmp_path / "test.duckdb", vintages=vintages)
    with duckdb.connect(str(dest), read_only=True) as conn:
        assert dict(conn.execute(
            "SELECT key, value FROM metadata WHERE key IN ('hp_note', 'hp_url')"
        ).fetchall()) == {"hp_note": note, "hp_url": url}
        for table in ("lsoa_demographics", "lsoa_service_quality", "lsoa_centroids"):
            rows = conn.execute(f"SELECT hp_note, hp_url FROM {table}").fetchall()
            assert rows == [(note, url)] * 2


def test_unmatched_ed_data_does_not_claim_ed_provenance() -> None:
    areas = pd.DataFrame({"ed_code": ["001001"]})
    hp = pd.DataFrame({"ed_code": ["002001"], "hp_relative": [-1.5], "hp_decile": [4]})
    built = _merge_hp(areas, hp)

    reason = "No Pobal HP 2022 score matched the CSO area IDs."
    assert _deprivation_vintage(built) == {"hole": reason, "hp": None}
    assert built["hp_relative"].isna().all() and built["hp_decile"].isna().all()
    assert built["hp_relative_reason"].tolist() == [reason]


@pytest.mark.parametrize("source_available", [False, True], ids=["source-absent", "partial-ed"])
def test_missing_hp_remains_null_through_bands_warehouse_and_score(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, source_available: bool,
) -> None:
    areas = pd.DataFrame({
        "sa_code": ["a", "b", "c", "d"],
        "ed_code": ["001001", "001002", "001003", "001004"],
        "lat": [53.3, 53.4, 53.5, 53.6],
        "lon": [-6.2] * 4,
        "population": [100, 200, 300, 400],
        "region": ["dublin"] * 4,
    })
    # The source's zero is a real score. The fourth SA shares its county, with no ED match.
    hp = pd.DataFrame({
        "ed_code": areas["ed_code"].iloc[:3],
        "hp_relative": [-12.5, 3.125, 0.0],
        "hp_decile": [1, 8, 6],
        "region": ["dublin"] * 3,
    })
    stops = pd.DataFrame({"stop_id": ["one"], "stop_lat": [53.4], "stop_lon": [-6.2]})
    joined = _merge_hp(areas, hp if source_available else None)
    built = build_ireland_areas(areas=joined, stops=stops)
    raw = tmp_path / "raw"
    (raw / "ireland").mkdir(parents=True)
    areas[["sa_code", "population"]].rename(
        columns={"sa_code": "GUID", "population": "T1_1AGETT"}
    ).to_csv(raw / "ireland" / "saps_2022.csv", index=False)
    built = load_ie1_areas(built, raw)

    n_scored, reason = (3, _ED_MISSING) if source_available else (0, _SOURCE_UNAVAILABLE)
    missing = built.iloc[n_scored:]
    for col in ("hp_relative", "hp_decile", "imd_score", "imd_decile", "observed_hp_relative"):
        assert missing[col].isna().all()
    for col in ("hp_relative_reason", "hp_decile_reason"):
        assert missing[col].tolist() == [reason] * len(missing)
    if source_available:
        observed_scores = built["hp_relative"].iloc[:3].to_numpy()
        assert observed_scores.tobytes() == hp["hp_relative"].to_numpy().tobytes()
        observed_ranks = built["hp_decile"].iloc[:3].to_numpy(dtype=np.int64)
        assert observed_ranks.tobytes() == hp["hp_decile"].to_numpy().tobytes()

    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(tmp_path))
    cfg = PipelineConfig(project_root=tmp_path)
    paths = write_processed(built, cfg.processed_dir)
    bands_path = write_ireland_bands(cfg)
    assert bands_path is not None
    for path in (paths["centroids"], bands_path):
        frame = pd.read_parquet(path)
        assert frame["imd_decile"].iloc[n_scored:].isna().all()
        assert frame["hp_decile_reason"].iloc[n_scored:].tolist() == [reason] * len(missing)

    dest = build_ireland_warehouse(built, tmp_path / "test.duckdb")
    with duckdb.connect(str(dest), read_only=True) as conn:
        for table in ("lsoa_demographics", "lsoa_service_quality", "lsoa_centroids"):
            assert conn.execute(
                f"SELECT imd_decile, hp_decile_reason FROM {table} WHERE imd_decile IS NULL"
            ).fetchall() == [(None, reason)] * len(missing)
        correlation = load_section_stats(conn, "all", "all")["d1_coverage_deprivation"]
        score = score_for_filter(conn)
        equity = conn.execute(
            """SELECT stats->>'n_sas', stats->>'population', stats->'unavailable'->>'hp_decile'
               FROM section_results WHERE region='all' AND urban_rural='all'
               AND section_id='d6_transport_poverty'"""
        ).fetchone()
    assert correlation["n_observations"] == n_scored
    assert correlation["unavailable"]["hp_relative"] == reason
    if source_available:
        expected_r = pearsonr(hp["hp_relative"], built["stops_per_1k"].iloc[:3]).statistic
        assert correlation["r"] == expected_r
        assert "deprivation_service" not in score.dropped
        assert reason not in (score.note or "")
        assert equity == ("1", "100.0", reason)
    else:
        assert correlation["r"] is None and correlation["reason"] == reason
        assert "deprivation_service" in score.dropped
        assert score.note is not None and reason in score.note
        assert score.score is not None
        assert equity == (None, None, reason)

    rewrite_ireland_section_results(dest)
    with duckdb.connect(str(dest), read_only=True) as conn:
        refreshed = load_section_stats(conn, "all", "all")["d1_coverage_deprivation"]
        assert refreshed == correlation
