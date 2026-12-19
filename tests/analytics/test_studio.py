"""Studio patch validation and walk-to-stop (no PBF)."""

from pathlib import Path

import pandas as pd
import pytest

from aequitas.analytics.centroids import filter_centroids_for_studio
from aequitas.analytics.score import compute_score
try:
    import aequitas.ireland  # noqa: F401

    _HAS_IRELAND = True
except ImportError:
    _HAS_IRELAND = False

from aequitas.analytics.studio import (
    WALK_LABEL,
    apply_studio,
    parse_studio_patch,
    parse_upload_text,
    walk_to_stop_delta,
    winners_losers_csv,
)


def test_patch_validation_requires_ops():
    patch, err = parse_studio_patch({"country": "england", "ops": []})
    assert patch is None
    assert err and "at least one" in err.lower()


@pytest.mark.skipif(not _HAS_IRELAND, reason="Ireland pack not on this branch")
def test_patch_rejects_england_click_on_ireland():
    patch, err = parse_studio_patch(
        {
            "country": "ireland",
            "region": "cork",
            "urban_rural": "all",
            "ops": [{"op": "add_stop", "lat": 52.483, "lon": -1.9, "name": "Birmingham"}],
        }
    )
    assert patch is None
    assert err and "Republic" in err


@pytest.mark.skipif(not _HAS_IRELAND, reason="Ireland pack not on this branch")
def test_patch_accepts_cork_click_on_ireland():
    patch, err = parse_studio_patch(
        {
            "country": "ireland",
            "ops": [{"op": "add_stop", "lat": 51.9, "lon": -8.47, "name": "Cork"}],
        }
    )
    assert err is None
    assert patch is not None


def test_patch_rejects_point_outside_england():
    patch, err = parse_studio_patch(
        {
            "country": "england",
            "region": "all",
            "urban_rural": "all",
            "ops": [{"op": "add_stop", "lat": 48.8, "lon": 2.3, "name": "Paris"}],
        }
    )
    assert patch is None
    assert err and "outside England" in err


def test_patch_accepts_add_stop_in_england():
    patch, err = parse_studio_patch(
        {
            "country": "england",
            "region": "E12000005",
            "urban_rural": "all",
            "source": "drawn",
            "ops": [{"op": "add_stop", "lat": 52.48, "lon": -1.9, "name": "Birmingham"}],
        }
    )
    assert err is None
    assert patch is not None
    assert patch.ops[0].op == "add_stop"


def test_frequency_needs_factor():
    _, err = parse_studio_patch(
        {"country": "england", "ops": [{"op": "frequency_uplift"}]}
    )
    assert err and "factor" in err.lower()


def test_csv_upload_two_rows():
    text = "lat,lon,name\n52.5,-1.9,A\n52.51,-1.91,B\n"
    ops, err = parse_upload_text(text, filename="stops.csv")
    assert err is None
    assert len(ops) == 2
    assert ops[0].op == "add_stop"


def test_walk_to_stop_two_centroids_one_stop():
    centroids = pd.DataFrame(
        [
            {"area": "E01000001", "lat": 52.5, "lon": -1.9, "pop": 1000, "imd_decile": 1},
            {"area": "E01000002", "lat": 53.8, "lon": -1.5, "pop": 800, "imd_decile": 8},
        ]
    )
    # Stop sits on the first centroid only (~0 m).
    after = walk_to_stop_delta(centroids, [], [(52.5, -1.9)], region="all", urban_rural="all")
    assert after["people_gained"] == 1000
    assert after["people_lost"] == 0
    assert after["score_before"] is not None
    assert after["score_after"] is not None
    assert after["score_after"] > after["score_before"]
    # Score uses only the 400 m term — same function as Wave 2.
    only_400 = compute_score({"pop_within_400m": after["share_after"]}, n_areas=2)
    assert after["score_after"] == pytest.approx(only_400.score)
    assert after["deciles"][0]["imd_decile"] == 1


def test_score_before_after_when_only_400m_changes():
    centroids = pd.DataFrame(
        [{"area": "A", "lat": 52.5, "lon": -1.9, "pop": 500, "imd_decile": 3}]
    )
    terms = {
        "pop_within_400m": 0.0,
        "evening_served": 0.8,
        "weekday_frequency": 0.6,
        "deprivation_service": 0.7,
    }
    before_stops: list[tuple[float, float]] = []
    after_stops = [(52.5, -1.9)]
    out = walk_to_stop_delta(
        centroids, before_stops, after_stops, region="E12000005", urban_rural="all", other_terms=terms
    )
    expected_before = compute_score({**terms, "pop_within_400m": 0.0}, n_areas=1, region="E12000005")
    expected_after = compute_score({**terms, "pop_within_400m": 1.0}, n_areas=1, region="E12000005")
    assert out["score_before"] == pytest.approx(expected_before.score)
    assert out["score_after"] == pytest.approx(expected_after.score)


@pytest.mark.parametrize(
    ("dtype", "reason"),
    [
        ("Int64", "No Pobal HP score matched this area."),
        ("float64", "The area has no F-EDI rank."),
    ],
    ids=["ireland-pd-na", "france-nan"],
)
def test_walk_to_stop_includes_unranked_residents_in_totals(
    dtype: str, reason: str,
) -> None:
    centroids = pd.DataFrame({
        "lat": [53.0, 53.1, 53.2, 53.3],
        "lon": [-6.0] * 4,
        "pop": [100, 200, 300, 400],
        "imd_decile": pd.Series([5, None, None, None], dtype=dtype),
        "imd_decile_reason": [pd.NA, reason, reason, pd.NA],
    })
    result = walk_to_stop_delta(
        centroids, [(53.2, -6.0)], [(53.0, -6.0), (53.1, -6.0)],
        region="all", urban_rural="all",
    )
    assert result["people_gained"] == result["people_lost"] == 300
    assert result["share_before"] == result["share_after"] == 0.3
    assert result["n_areas"] == 4
    assert result["deciles"] == [{"imd_decile": 5, "people_gained": 100, "people_lost": 0}]
    assert result["people_unranked"] == 900
    assert result["unranked_reasons"] == {reason: 500}
    assert result["areas"][1]["imd_decile"] is None
    assert result["areas"][1]["imd_decile_reason"] == reason
    assert result["areas"][3]["imd_decile"] is None
    assert "imd_decile_reason" not in result["areas"][3]


@pytest.mark.parametrize("with_reason", [True, False], ids=["with-reason", "legacy"])
def test_apply_studio_preserves_ireland_reason_through_live_loader(
    tmp_path: Path, with_reason: bool,
) -> None:
    import duckdb

    from aequitas.api.routers.studio import _load_centroids

    processed = tmp_path / "ireland"
    processed.mkdir()
    reason = "No Pobal HP score matched this area."
    codes = ["267001001", "267001002"]
    centroids = pd.DataFrame({"area": codes, "lat": [53.34, 53.35], "lon": [-6.26, -6.26]})
    centroids.to_parquet(processed / "sa_centroids.parquet", index=False)
    demo = centroids.assign(
        sa_code=codes, lsoa_code=codes, population=[150, 100], name=["A", "B"],
        hp_decile=pd.array([None, 5], dtype="Int64"),
        imd_decile=pd.array([None, 5], dtype="Int64"),
    ).drop(columns="area")
    if with_reason:
        demo["hp_decile_reason"] = [reason, None]
    with duckdb.connect(":memory:") as db:
        db.register("demo", demo)
        db.execute("CREATE TABLE lsoa_demographics AS SELECT * FROM demo")
        loaded = _load_centroids(db, "all", "all", processed)
    patch, err = parse_studio_patch({
        "country": "ireland", "ops": [{"op": "add_stop", "lat": 53.34, "lon": -6.26}],
    })
    assert err is None and patch is not None
    studio = apply_studio(patch, centroids=loaded, baseline_stops=[])
    result = studio.to_dict()
    area = next(row for row in result["areas"] if row["area"] == codes[0])
    assert area["imd_decile"] is None
    assert area.get("imd_decile_reason") == (reason if with_reason else None)
    assert result["people_unranked"] == result["people_gained"] == 150
    assert result.get("unranked_reasons", {}) == ({reason: 150} if with_reason else {})
    assert "Ireland" in result["narrative"]
    assert "HP decile (Ireland ranks)" in winners_losers_csv(studio)


def test_walk_to_stop_preserves_stored_zero_decile() -> None:
    centroids = pd.DataFrame({"lat": [53.3], "lon": [-6.2], "pop": [100], "imd_decile": [0]})
    result = walk_to_stop_delta(centroids, [], [(53.3, -6.2)], region="all", urban_rural="all")
    assert result["areas"][0]["imd_decile"] == 0
    assert result["deciles"] == [{"imd_decile": 0, "people_gained": 100, "people_lost": 0}]
    assert "people_unranked" not in result


def test_studio_loader_suppresses_legacy_county_deciles(tmp_path: Path) -> None:
    import duckdb

    from aequitas.api.routers.studio import _load_centroids

    processed = tmp_path / "ireland"
    processed.mkdir()
    centroids = pd.DataFrame({
        "area": ["HP-cork", "HP-dublin"], "lat": [51.9, 53.35], "lon": [-8.47, -6.26],
    })
    centroids.to_parquet(processed / "sa_centroids.parquet", index=False)
    demo = centroids.assign(sa_code=centroids["area"], population=[None, None], hp_decile=[1, 10])
    with duckdb.connect(":memory:") as db:
        db.register("demo", demo)
        db.execute("CREATE TABLE lsoa_demographics AS SELECT * FROM demo")
        loaded = _load_centroids(db, "all", "all", processed)

    assert loaded["imd_decile"].isna().all()
    assert loaded["imd_decile_reason"].str.contains("county", case=False).all()


@pytest.mark.parametrize("population", [None, 100])
def test_studio_excludes_and_counts_unknown_population(population: int | None) -> None:
    centroids = pd.DataFrame({
        "lat": [53.3, 53.4], "lon": [-6.2, -6.2], "pop": [None, population], "imd_decile": [1, 9],
    })
    before, after = [], [(53.3, -6.2), (53.4, -6.2)]
    result = walk_to_stop_delta(centroids, before, after, region="all", urban_rural="all")
    assert result["n_areas_unknown_population"] == (2 if population is None else 1)
    assert result["people_gained"] == population
    assert result["share_after"] == (None if population is None else 1.0)
    assert result["areas"][0]["covered_after"]
    assert result["areas"][0]["pop"] is result["areas"][0]["delta_people"] is None
    assert result["areas"][0]["pop_reason"]
    assert [row["imd_decile"] for row in result["deciles"]] == ([] if population is None else [9])


@pytest.mark.parametrize(
    ("code_column", "decile_column"),
    [("lsoa_code", "imd_decile"), ("buurt_code", "ses_decile"), ("iris_code", "fedi_decile")],
    ids=["england", "netherlands", "france"],
)
def test_studio_complete_pack_inputs_keep_coverage_and_ranks(
    code_column: str, decile_column: str,
) -> None:
    pts = pd.DataFrame({"area": ["a", "b"], "lat": [52.5, 52.6], "lon": [-1.9, -1.9]})
    demo = pd.DataFrame({code_column: ["a", "b"], "population": [150, 450], decile_column: [2, 8]})
    if decile_column != "imd_decile":
        demo["imd_decile"] = demo[decile_column]
    centroids = filter_centroids_for_studio(demo, pts, region="all", urban_rural="all")
    out = walk_to_stop_delta(
        centroids, [(52.6, -1.9)], [(52.5, -1.9)], region="all", urban_rural="all",
    )
    assert (out["people_gained"], out["people_lost"]) == (150, 450)
    assert (out["share_before"], out["share_after"]) == (0.75, 0.25)
    assert out["deciles"] == [
        {"imd_decile": 2, "people_gained": 150, "people_lost": 0},
        {"imd_decile": 8, "people_gained": 0, "people_lost": 450},
    ]
    assert "n_areas_unknown_population" not in out


def test_apply_studio_labels_walk_to_stop():
    centroids = pd.DataFrame(
        [{"area": "A", "lat": 52.5, "lon": -1.9, "pop": 100, "imd_decile": 2}]
    )
    patch, err = parse_studio_patch(
        {
            "country": "england",
            "region": "all",
            "urban_rural": "all",
            "ops": [{"op": "add_stop", "lat": 52.5, "lon": -1.9}],
        }
    )
    assert err is None and patch
    result = apply_studio(patch, centroids=centroids, baseline_stops=[])
    assert result.ok
    assert "walk-to-stop" in result.note
    assert WALK_LABEL.split(",")[0] in result.note
    assert "45-minute" in result.note


def test_frequency_without_r5py_is_honest(tmp_path):
    centroids = pd.DataFrame(
        [{"area": "A", "lat": 52.5, "lon": -1.9, "pop": 100, "imd_decile": 2}]
    )
    patch, _ = parse_studio_patch(
        {
            "country": "england",
            "ops": [{"op": "frequency_uplift", "factor": 1.5}],
        }
    )
    assert patch
    result = apply_studio(
        patch,
        centroids=centroids,
        baseline_stops=[],
        raw_dir=tmp_path,
        processed_dir=tmp_path,
    )
    assert result.needs_r5py
    assert "r5py" in result.note.lower()
    assert "1.1" not in result.note


def test_apply_empty_centroids_is_honest():
    patch, _ = parse_studio_patch(
        {"country": "england", "ops": [{"op": "add_stop", "lat": 52.5, "lon": -1.9}]}
    )
    assert patch
    result = apply_studio(patch, centroids=pd.DataFrame(), baseline_stops=[])
    assert result.mode == "needs_centroids"
    assert result.people_gained == 0
    assert result.score_before == result.score_after


def test_region_filter_does_not_credit_other_itl1():
    from aequitas.analytics.centroids import filter_centroids_for_studio

    demo = pd.DataFrame(
        [
            {
                "lsoa_cd": "E010WM001",
                "lsoa_nm": "WM rural 1",
                "population": 900,
                "imd_decile": 4,
                "region": "West Midlands",
                "urban_rural": "Rural",
            },
            {
                "lsoa_cd": "E010YK001",
                "lsoa_nm": "York 1",
                "population": 800,
                "imd_decile": 6,
                "region": "Yorkshire and The Humber",
                "urban_rural": "Rural",
            },
        ]
    )
    pts = pd.DataFrame(
        [
            {"lsoa_code": "E010WM001", "lat": 52.4, "lon": -2.3},
            {"lsoa_code": "E010YK001", "lat": 54.0, "lon": -1.1},
        ]
    )
    wm = filter_centroids_for_studio(demo, pts, region="E12000005", urban_rural="rural")
    assert list(wm["area"]) == ["E010WM001"]
    out = walk_to_stop_delta(wm, [], [(54.0, -1.1)], region="E12000005", urban_rural="rural")
    assert out["people_gained"] == 0


def test_uncovered_centroid_fixture_moves_score_and_people():
    """Tiny real-shaped frame (also tests/fixtures/studio_centroids.parquet)."""
    from pathlib import Path

    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "studio_centroids.parquet"
    pts = pd.read_parquet(fixture)
    assert len(pts) >= 5
    centroids = pd.DataFrame(
        [
            {"area": "E01000011", "name": "Desert A", "lat": 52.35, "lon": -2.45, "pop": 1200, "imd_decile": 2},
            {"area": "E01000012", "name": "Covered B", "lat": 52.48, "lon": -1.90, "pop": 800, "imd_decile": 7},
            {"area": "E01000013", "name": "Far C", "lat": 52.20, "lon": -2.70, "pop": 400, "imd_decile": 3},
            {"area": "E01000014", "name": "Near D", "lat": 52.351, "lon": -2.449, "pop": 350, "imd_decile": 2},
            {"area": "E01000015", "name": "East E", "lat": 52.55, "lon": -1.70, "pop": 500, "imd_decile": 8},
        ]
    )
    # Existing stop covers only B (~0 m).
    baseline = [(52.48, -1.90)]
    patch, err = parse_studio_patch(
        {
            "country": "england",
            "region": "E12000005",
            "urban_rural": "rural",
            "ops": [{"op": "add_stop", "lat": 52.35, "lon": -2.45, "name": "New desert stop"}],
        }
    )
    assert err is None and patch
    terms = {"evening_served": 0.5, "weekday_frequency": 0.4, "deprivation_service": 0.6}
    result = apply_studio(patch, centroids=centroids, baseline_stops=baseline, other_terms=terms)
    assert result.mode == "walk_to_stop"
    assert result.people_gained > 0
    assert result.score_after is not None and result.score_before is not None
    assert result.score_after > result.score_before
    assert any(d["people_gained"] > 0 for d in result.deciles)


@pytest.mark.skipif(not _HAS_IRELAND, reason="Ireland pack not on this branch")
def test_ireland_studio_empty_centroids_is_honest():
    patch, _ = parse_studio_patch(
        {"country": "ireland", "ops": [{"op": "add_stop", "lat": 53.3, "lon": -6.2}]}
    )
    assert patch
    result = apply_studio(patch, centroids=pd.DataFrame())
    assert result.mode == "needs_centroids"
    assert "centroid" in result.note.lower() or "walk-to-stop" in result.note.lower()
