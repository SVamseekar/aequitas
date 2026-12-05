"""Stale-national guard for France reach consumers (lands with FR-6 pipeline)."""

import hashlib
import json
import sys
from collections.abc import Callable
from pathlib import Path

import pandas as pd
import pytest

from aequitas.france import destinations as dest
from aequitas.france import reach
from aequitas.france.pipeline import _load_access
from tests.france import test_reach

regional_reach = test_reach.regional_reach


def test_assemble_cli_publishes_both_contracts(
    tmp_path: Path, regional_reach: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    processed = tmp_path / "processed/france"
    frames = {slug: pd.read_parquet(path) for slug, path in regional_reach.items()}
    fingerprints = {slug: frame.attrs["input_fingerprint"] for slug, frame in frames.items()}
    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["reach", "--assemble"])
    reach.main()

    national = pd.read_parquet(processed / "reach_france.parquet")
    pd.testing.assert_frame_equal(national, pd.concat(frames.values(), ignore_index=True))
    assert json.loads(national.attrs["regional_fingerprints"]) == fingerprints
    assert (
        national.attrs["input_fingerprint"]
        == hashlib.sha256("".join(sorted(fingerprints.values())).encode()).hexdigest()
    )
    assert national[reach.COUNT_COLS].isna().sum().tolist() == [13, 13, 13]

    shared = pd.read_parquet(processed / "access_times.parquet")
    assert shared.columns.tolist() == [
        "lsoa",
        "dest_type",
        *reach.COUNT_COLS,
        "region",
        "reason",
        "reference_date",
    ]
    assert shared.dest_type.tolist() == ["jobs", "gp"] * 13
    assert shared.loc[shared.dest_type.eq("jobs"), "t_45"].tolist() == [0] * 13
    assert shared.loc[shared.dest_type.eq("gp"), reach.COUNT_COLS].isna().all().all()
    _, _, source = _load_access(processed)
    assert [record["file"] for record in source["reach"]] == ["reach_france.parquet"]


@pytest.mark.parametrize("assembled", [True, False], ids=["assembled", "legacy"])
def test_load_access_falls_back_after_regional_fingerprint_changes(
    tmp_path: Path, regional_reach: dict[str, Path], assembled: bool
) -> None:
    processed = tmp_path / "processed/france"
    path = regional_reach["bretagne"]
    updated = pd.read_parquet(path)
    if assembled:
        fingerprints = {
            slug: pd.read_parquet(region_path).attrs["input_fingerprint"]
            for slug, region_path in regional_reach.items()
        }
        national = pd.concat([pd.read_parquet(p) for p in regional_reach.values()])
        national.attrs["regional_fingerprints"] = json.dumps(fingerprints)
    else:
        national = updated.copy()
        for region_path in regional_reach.values():
            if region_path != path:
                region_path.unlink()
    dest.atomic_parquet(national, processed / "reach_france.parquet")
    _, _, source = _load_access(processed)
    assert source["reach"][0]["file"] == "reach_france.parquet"

    updated.attrs["input_fingerprint"] = "new-fingerprint"
    updated.loc[updated.dest_type.eq("jobs"), "t_45"] = 42
    dest.atomic_parquet(updated, path)
    if assembled:
        for slug, region_path in regional_reach.items():
            if slug != "bretagne":
                refreshed = pd.read_parquet(region_path)
                refreshed.attrs["input_fingerprint"] = "new-fingerprint"
                dest.atomic_parquet(refreshed, region_path)
    _, loaded, source = _load_access(processed)
    bretagne_jobs = loaded.region.eq("bretagne") & loaded.dest_type.eq("jobs")
    assert loaded.loc[bretagne_jobs, "t_45"].item() == 42
    assert all(record["file"].startswith("reach/") for record in source["reach"])


def test_reach_rejects_unvalidated_national_and_mixed_dates(
    tmp_path: Path, regional_reach: dict[str, Path],
) -> None:
    processed = tmp_path / "processed/france"
    frames = {slug: pd.read_parquet(path) for slug, path in regional_reach.items()}
    national = pd.concat(frames.values(), ignore_index=True)
    national.attrs["regional_fingerprints"] = json.dumps({
        slug: frame.attrs["input_fingerprint"] for slug, frame in frames.items()
    })
    national.to_parquet(processed / "reach_france.parquet")

    for path in regional_reach.values():
        path.unlink()
    _, loaded, source = _load_access(processed)
    assert loaded.empty and "fingerprint" in source["reach_reason"]

    for slug, frame in frames.items():
        frame.to_parquet(regional_reach[slug])
    updated = frames["bretagne"].assign(reference_date="2026-08-20")
    updated.attrs["input_fingerprint"] = "updated"
    updated.to_parquet(regional_reach["bretagne"])
    with pytest.raises(ValueError, match="reference_date"):
        _load_access(processed)


def test_load_access_uses_recomputed_scores_in_routing_rows(
    tmp_path: Path, regional_reach: dict[str, Path],
) -> None:
    processed = tmp_path / "processed/france"
    path = regional_reach["bretagne"]
    old = pd.read_parquet(path)
    old.assign(sfca_score=0.25, sfca_score_norm=0.5).to_parquet(path)
    score = old[["iris_code", "reference_date"]].drop_duplicates().assign(
        sfca_score=float("nan"), sfca_score_norm=float("nan"),
        sfca_reason="unknown_catchment_population",
    )
    score.to_parquet(processed / "iris_2sfca.parquet")

    _, routed, _ = _load_access(processed)
    updated = routed.loc[routed["region"].eq("bretagne")]
    assert updated["sfca_score_norm"].isna().all()
    assert updated["sfca_reason"].eq("unknown_catchment_population").all()
    assert updated["t_45"].fillna(-1).tolist() == old["t_45"].fillna(-1).tolist()


@pytest.mark.parametrize("load", [_load_access, reach.assemble_reach], ids=["fallback", "assemble"])
def test_regional_reach_rejects_mixed_same_date_input_snapshots(
    tmp_path: Path, regional_reach: dict[str, Path], load: Callable[[Path], object],
) -> None:
    processed = tmp_path / "processed/france"
    for slug, path in regional_reach.items():
        frame = pd.read_parquet(path)
        frame.attrs["input_fingerprint"] = "updated-destinations" if slug == "bretagne" else "original"
        frame.to_parquet(path)

    with pytest.raises(ValueError, match="differing input_fingerprint"):
        load(processed)
    assert not (processed / "reach_france.parquet").exists()
