"""Multi-origin IRIS reach: piece selection, weighting, and rebuild-safe origin loading."""

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from conftest import pin_iris_polygons, write_census, write_iris_inputs, write_pinned_grid
from shapely.geometry import box
from test_demographics import _origin_case
from test_reach import DAY, points, tiny_gtfs

from aequitas.core.config import PipelineConfig
from aequitas.france import demographics, pipeline, reach
from aequitas.france.constants import IRIS_POLYGONS_FILE


@pytest.mark.parametrize(
    "xs, population, expected",
    [
        # Medoid first (index 0), then by population, skipping pieces within 200 m of a choice.
        ([0, 150, 1000, 1100, 2000, 3000], [60, 20, 10, 9, 5, 4], [0, 2, 4]),
        # Exactly 200 m apart counts as apart.
        ([0, 200], [3, 1], [0, 1]),
        # Fewer separated pieces than K.
        ([0, 50, 120], [7, 4, 3], [0]),
    ],
)
def test_origin_pieces_are_medoid_then_most_populated_apart(
    xs: list[int], population: list[int], expected: list[int]
) -> None:
    metric = np.column_stack([xs, np.zeros(len(xs))]).astype(float)
    chosen = demographics._origin_pieces(metric, np.array(population, dtype=float))
    assert chosen.tolist() == expected


def test_origin_list_has_population_weights_and_medoid_first() -> None:
    centres = [(3600100 + 1000 * i, 2800100) for i in range(4)]
    legacy, shapes, cells = _origin_case(
        box(3600000, 2800000, 3603200, 2800200), centres, [60.0, 25.0, 10.0, 5.0]
    )
    iris, pieces = demographics.weighted_iris_origin_pieces(legacy, shapes, [cells])
    assert pieces.origin_rank.tolist() == [0, 1, 2]
    # The fourth cell is past the cap: its 5 residents go to the nearest origin, the third.
    assert pieces.population.tolist() == pytest.approx([60, 25, 15])
    assert pieces.weight.tolist() == pytest.approx([0.60, 0.25, 0.15])
    assert pieces.origin_method.eq("filosofi_200m_2021_medoid").all()
    assert pieces.loc[0, ["lat", "lon"]].tolist() == iris.loc[0, ["lat", "lon"]].tolist()
    assert pieces.lon.is_monotonic_increasing
    pd.testing.assert_frame_equal(iris, demographics.weighted_iris_origins(legacy, shapes, [cells]))


def test_skipped_pieces_give_their_population_to_the_nearest_origin() -> None:
    # A one-resident medoid, four 500-resident pieces within 199 m of it, 50 residents at 1 km.
    metric = np.array([(0, 0), (-150, 0), (150, 0), (0, -150), (0, 150), (1000, 0)], dtype=float)
    population = np.array([1.0, 500, 500, 500, 500, 50])
    # Pieces go in directly: real 200 m cells cannot sit this close together.
    _, _, _, pieces = demographics._medoid_origins(np.zeros(6, dtype=int), population, metric)
    assert pieces.x.tolist() == [0, 1000]
    assert pieces.population.tolist() == [2001, 50]


def test_iris_without_grid_weight_keeps_one_legacy_origin() -> None:
    legacy, shapes, cells = _origin_case(
        box(3600000, 2800000, 3600200, 2800200), [(3609100, 2800100)], [10.0]
    )
    _, pieces = demographics.weighted_iris_origin_pieces(legacy, shapes, [cells])
    assert pieces[["origin_rank", "weight"]].values.tolist() == [[0, 1.0]]
    assert pieces.lat.tolist() == legacy.lat.tolist()
    assert pieces.origin_method.tolist() == ["legacy_no_grid_weight"]


def areas() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "iris_code": ["A", "C", "D", "F"],
            "region": "ile-de-france",
            "lon": [2.30, 2.32, np.nan, 2.35],
            "lat": [48.8, 48.8, np.nan, 48.8],
            "population": 100,
        }
    )


def origin_table() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "iris_code": ["A", "A", "C", "C", "D", "F", "F"],
            "origin_rank": [0, 1, 0, 1, 0, 0, 1],
            "lon": [2.30, 2.31, 2.32, 2.33, np.nan, 2.35, 2.36],
            "lat": [48.8, 48.8, 48.8, 48.8, np.nan, 48.8, 48.8],
            "weight": [0.75, 0.25, 0.6, 0.4, 1.0, 0.5, 0.5],
            "origin_method": "filosofi_200m_2021_medoid",
        }
    )


class MultiRouter:
    # Destinations are jobs J and K, then gp, school, hospital, supermarket.
    # C#0, F#0 and F#1 have no walk link.
    minutes = {
        "A#0": [15, 30, 45, 46, None, None],
        "A#1": [15, 0, 15, 16, None, None],
        "C#1": [10, 10, None, None, None, None],
    }

    def routable(self, frame: pd.DataFrame) -> pd.Series:
        return frame.iris_code.isin(self.minutes)

    def matrix(self, starts: pd.DataFrame, ends: pd.DataFrame, day: str) -> pd.DataFrame:
        return pd.DataFrame(
            [
                (code, dest_id, time)
                for code in starts.iris_code
                for dest_id, time in zip(ends.dest_id, self.minutes[code], strict=True)
            ],
            columns=["from_id", "to_id", "travel_time"],
        )


def test_counts_are_population_weighted_means_over_routed_origins(tmp_path: Path) -> None:
    origin_table().to_parquet(tmp_path / "iris_origins.parquet")
    expanded = reach.load_origin_points(tmp_path, areas())
    assert expanded.iris_code.tolist() == ["A#0", "A#1", "C#0", "C#1", "D#0", "F#0", "F#1"]
    counts = reach.route_chunk(expanded, points(), MultiRouter(), DAY)
    out = reach.combine_origins(counts, expanded)
    assert out.lsoa.tolist() == out.iris_code.tolist()
    out = out.set_index(["iris_code", "dest_type"])
    assert len(out) == 4 * 5
    # A#0 jobs [1, 2, 2] and A#1 jobs [2, 2, 2], weighted 0.75 and 0.25.
    assert out.loc[("A", "jobs"), reach.COUNT_COLS].tolist() == [1.25, 2, 2]
    # A#0 school [0, 0, 0] and A#1 school [0, 1, 1].
    assert out.loc[("A", "school"), reach.COUNT_COLS].tolist() == [0, 0.25, 0.25]
    # An unlinked piece is unknown, not zero: weights renormalise over routed pieces.
    assert out.loc[("C", "jobs"), reach.COUNT_COLS].tolist() == [2, 2, 2]
    assert out.loc[("C", "jobs"), ["n_origins", "n_origins_routed"]].tolist() == [2, 1]
    assert pd.isna(out.loc[("C", "jobs"), "reason"])
    for code, reason in [("D", "missing_or_invalid_origin"), ("F", "no_walk_link_to_network")]:
        assert out.loc[code, reach.COUNT_COLS].isna().all().all()
        assert out.loc[code, "reason"].eq(reason).all()
    assert out.reference_date.eq(DAY).all() and out.region.eq("ile-de-france").all()


def test_missing_origin_table_means_one_origin_per_iris(tmp_path: Path) -> None:
    expanded = reach.load_origin_points(tmp_path, areas())
    assert expanded.iris_code.tolist() == ["A#0", "C#0", "D#0", "F#0"]
    assert expanded.weight.eq(1).all()


@pytest.mark.parametrize(
    "damage, message",
    [
        (lambda t: t.loc[t.iris_code.ne("C")], "missing"),
        (lambda t: t.assign(lon=t.lon + 0.001), "disagree"),
        (lambda t: t.assign(weight=t.weight / 2), "weights"),
    ],
)
def test_stale_or_broken_origin_table_is_rejected(
    tmp_path: Path, damage: Callable[[pd.DataFrame], pd.DataFrame], message: str
) -> None:
    damage(origin_table()).to_parquet(tmp_path / "iris_origins.parquet")
    with pytest.raises(ValueError, match=message):
        reach.load_origin_points(tmp_path, areas())


def test_run_reach_routes_every_origin_and_publishes_one_row_per_iris(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    (raw / "nap_gtfs").mkdir(parents=True)
    processed.mkdir()
    tiny_gtfs(raw / "nap_gtfs/1.zip")
    (raw / "nap_gtfs_catalog.json").write_text('[{"resource_id":1,"url":"fixture"}]')
    (raw / "france-latest.osm.pbf").write_bytes(b"placeholder")
    write_iris_inputs(processed, areas(), monkeypatch)
    origin_table().to_parquet(processed / "iris_origins.parquet")
    reach.prepare_supply(raw, processed)
    for kind, frame in points().groupby("dest_type"):
        frame.to_parquet(processed / f"destinations_{kind}.parquet")
    monkeypatch.setattr(reach, "r5_jar_fingerprint", lambda: "fixture-jar")
    monkeypatch.setattr(reach, "extract_osm", lambda *args, **kwargs: None)
    monkeypatch.setattr(reach, "regional_gtfs", lambda *args: [raw / "nap_gtfs/1.zip"])
    monkeypatch.setattr(reach, "screen_gtfs", lambda paths, **kwargs: (paths, {}))
    monkeypatch.setattr(reach, "R5Router", lambda extract, gtfs: MultiRouter())
    reach.run_reach(raw, processed, areas(), "ile-de-france", chunk_size=3)
    out = pd.read_parquet(processed / "reach/ile-de-france/reach_france.parquet")
    assert len(out) == 20 and not out.duplicated(["iris_code", "dest_type"]).any()
    row = out.set_index(["iris_code", "dest_type"]).loc[("A", "jobs")]
    assert row[reach.COUNT_COLS].tolist() == [1.25, 2, 2]
    assert row.n_origins == 2 and np.isfinite(row.sfca_score)
    # The supply snapshot only depends on the primary IRIS origins. A weight
    # edit uses the same travel minutes and yields the same result as a fresh route.
    origin_table().assign(weight=[0.5, 0.5, 0.6, 0.4, 1.0, 0.5, 0.5]).to_parquet(
        processed / "iris_origins.parquet"
    )
    monkeypatch.setattr(reach, "R5Router", lambda *args: pytest.fail("router rebuilt"))
    reach.run_reach(raw, processed, areas(), "ile-de-france", chunk_size=2)
    weighted = pd.read_parquet(processed / "reach/ile-de-france/reach_france.parquet")
    starts = reach.load_origin_points(processed, areas())
    expected = reach.combine_origins(
        reach.route_chunk(starts, points(), MultiRouter(), DAY), starts
    )
    pd.testing.assert_frame_equal(weighted[expected.columns], expected, check_exact=True)
    assert weighted.attrs["input_fingerprint"] != out.attrs["input_fingerprint"]


def test_apply_processed_origins_replaces_old_coordinates(tmp_path: Path) -> None:
    old = areas().assign(lat=40.0, lon=1.0, origin_method="filosofi_200m_2021")
    origin_table().to_parquet(tmp_path / "iris_origins.parquet")
    out = demographics.apply_processed_origins(old, tmp_path)
    pd.testing.assert_series_equal(out.lat, areas().lat)
    pd.testing.assert_series_equal(out.lon, areas().lon)
    assert out.origin_method.eq("filosofi_200m_2021_medoid").all()
    assert out.population.tolist() == old.population.tolist()
    origin_table().query("iris_code != 'F'").to_parquet(tmp_path / "iris_origins.parquet")
    with pytest.raises(ValueError, match="missing"):
        demographics.apply_processed_origins(old, tmp_path)


def test_supply_only_refreshes_origins_before_preparing_supply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["reach", "--supply-only"])
    calls = []
    monkeypatch.setattr(reach, "write_processed_origins", lambda raw, out: calls.append("write"))
    monkeypatch.setattr(reach, "prepare_supply", lambda *args: calls.append("supply"))
    reach.main()
    assert calls == ["write", "supply"]


class Loaded(Exception):
    pass


def _stale_areas(n: int = 12) -> pd.DataFrame:
    codes = [f"{i:09d}" for i in range(1, n + 1)]
    return pd.DataFrame(
        {"iris_code": codes, "com": "75056", "region": "ile-de-france", "lat": 40.0, "lon": 1.0}
    )


def _processed_origins(cfg: PipelineConfig, codes: pd.Series) -> None:
    folder = cfg.processed_dir / "france"
    folder.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "iris_code": codes,
            "origin_rank": 0,
            "lat": 48.8,
            "lon": 2.3,
            "weight": 1.0,
            "origin_method": "filosofi_200m_2021_medoid",
        }
    ).to_parquet(folder / "iris_origins.parquet")


def test_legacy_raw_uses_processed_origins_on_the_pinned_grid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(tmp_path))
    cfg = PipelineConfig(project_root=tmp_path)
    stale = _stale_areas().assign(iris_code=lambda df: "75056" + df.iris_code.str[-4:])
    (cfg.raw_dir / "france").mkdir(parents=True)
    _pin_legacy_grid(cfg.raw_dir / "france", stale, monkeypatch)
    stale.to_parquet(cfg.raw_dir / "france" / "iris_centroids.parquet")
    _processed_origins(cfg, stale.iris_code)
    fedi = pd.DataFrame({"iris_code": stale.iris_code, "fedi_score": np.linspace(0, 1, 12)})
    for name, value in (
        ("_load_fedi", fedi),
        ("_load_density", pd.DataFrame()),
        ("_load_iris_pop", pd.DataFrame()),
        ("_load_filosofi", pd.DataFrame()),
    ):
        monkeypatch.setattr(pipeline, name, lambda path, value=value: value)
    monkeypatch.setattr(pipeline, "merge_nap_feeds", lambda *_, **__: (None, [], {}))
    seen = {}

    def build(*, areas: pd.DataFrame, **_: object) -> None:
        seen["areas"] = areas
        raise Loaded

    monkeypatch.setattr(pipeline, "build_fr_areas", build)
    with pytest.raises(Loaded):
        pipeline._build_legacy_raw(cfg, tmp_path / "fr.duckdb")
    assert seen["areas"].lat.eq(48.8).all() and seen["areas"].lon.eq(2.3).all()


def test_legacy_processed_uses_processed_origins_on_the_pinned_grid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(tmp_path))
    cfg = PipelineConfig(project_root=tmp_path)
    stale = _stale_areas().assign(
        iris_code=lambda df: "75056" + df.iris_code.str[-4:], fedi_score=0.5,
    )
    (cfg.raw_dir / "france").mkdir(parents=True)
    _pin_legacy_grid(cfg.raw_dir / "france", stale, monkeypatch)
    _processed_origins(cfg, stale.iris_code)
    for mode in ("bus", "all"):
        stale.to_parquet(cfg.processed_dir / "france" / f"iris_table_{mode}.parquet")
    monkeypatch.setattr(pipeline, "load_nap_network", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(pipeline, "_score_terms", lambda df: {})
    monkeypatch.setattr(pipeline, "compute_score", lambda terms: SimpleNamespace(score=1.0))
    monkeypatch.setattr(pipeline, "_attach_environment_sources", lambda *args: None)
    seen = {}
    monkeypatch.setattr(
        pipeline, "build_france_warehouse", lambda by_mode, dest, **_: seen.update(by_mode)
    )
    pipeline._rebuild_legacy_processed(cfg, tmp_path / "fr.duckdb")
    assert sorted(seen) == ["all", "bus"]
    assert all(frame.lat.eq(48.8).all() for frame in seen.values())


def _pin_legacy_grid(
    raw: Path, areas: pd.DataFrame, monkeypatch: pytest.MonkeyPatch,
) -> None:
    census = areas.assign(population=10)
    write_pinned_grid(raw, census.iris_code)
    write_census(raw, census)
    monkeypatch.setattr(demographics, "IGN_IRIS_FEATURES", len(census))
    monkeypatch.setattr(demographics, "POPULATION_REFERENCE_2023", 10 * len(census))


@pytest.mark.parametrize("mode", ["centroids", "bus", "all"])
@pytest.mark.parametrize("defect", ["missing polygons", "2026 receipt", "stale areas"])
def test_legacy_warehouse_refuses_unproven_iris_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, defect: str,
) -> None:
    cfg = PipelineConfig(
        project_root=tmp_path, raw_dir=tmp_path / "raw", processed_dir=tmp_path / "processed",
    )
    raw = cfg.raw_dir / "france"
    processed = cfg.processed_dir / "france"
    raw.mkdir(parents=True)
    processed.mkdir(parents=True)
    areas = _stale_areas(2).assign(iris_code=["750560001", "750560002"])
    _pin_legacy_grid(raw, areas, monkeypatch)
    if mode == "centroids":
        path = raw / "iris_centroids.parquet"
        build = pipeline._build_legacy_raw
    else:
        path = processed / f"iris_table_{mode}.parquet"
        areas.to_parquet(processed / "iris_table_bus.parquet")
        build = pipeline._rebuild_legacy_processed
    areas.to_parquet(path)
    if defect == "missing polygons":
        (raw / IRIS_POLYGONS_FILE).unlink()
        build = pipeline._rebuild_from_processed
        reason = rf"Cannot publish legacy France inputs.*{IRIS_POLYGONS_FILE}"
    elif defect == "2026 receipt":
        pin_iris_polygons(raw, edition="2026-01-01")
        reason = r"Cannot publish legacy France inputs.*2026-01-01"
    else:
        areas.assign(iris_code=["750560001", "750560003"]).to_parquet(path)
        reason = rf"Cannot publish .*{path.name}.*do not match the RP 2023 IRIS geography"
    dest = tmp_path / "fr.duckdb"
    with pytest.raises(ValueError, match=reason):
        build(cfg, dest)
    assert not dest.exists()
