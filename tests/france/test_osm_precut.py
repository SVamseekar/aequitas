"""Keep standalone OSM cuts compatible with the FR-3 route cache."""

import hashlib
import json
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType

import pandas as pd
import pytest

from aequitas.france import reach

SLUGS = ["corse", "bretagne"]
PBF_DIGEST = "ab" * 32


def load_precut_script() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "scripts" / "fr_osm_precut.py"
    spec = spec_from_file_location("fr_osm_precut", path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, pd.DataFrame]:
    raw = tmp_path / "raw" / "france"
    processed = tmp_path / "processed" / "france"
    processed.mkdir(parents=True)
    origins = pd.DataFrame(
        {
            "iris_code": ["2A0010000", "350010000", "2A0020000"],
            "region": [*SLUGS, "corse"],
            "lon": [8.73, -1.68, -61.5],
            "lat": [41.92, 48.11, 16.2],
            "population": [100, 200, 100],
        }
    )
    origins.to_parquet(processed / "iris_table.parquet")

    def digest(path: Path) -> str:
        assert path == raw / "france-latest.osm.pbf"
        return PBF_DIGEST

    monkeypatch.setattr(reach, "sha256", digest)
    return raw, processed / "fr3_cache", origins


def test_precut_paths_match_region_loop(
    inputs: tuple[Path, Path, pd.DataFrame], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw, cache, origins = inputs
    precut = load_precut_script()
    jobs = precut.precut_jobs(raw, cache, SLUGS)
    assert list(jobs) == SLUGS
    for slug, (bounds, path) in jobs.items():
        expected_bounds = reach.routing_bounds(origins.loc[origins.region.eq(slug)])
        key = hashlib.sha256(
            json.dumps(
                [PBF_DIGEST, expected_bounds, reach.OSM_WAY_KEYS, reach.OSM_CUT_VERSION]
            ).encode()
        ).hexdigest()
        assert bounds == expected_bounds
        assert path == reach.regional_cut_path(raw, cache, slug)
        assert path == cache / "osm" / f"fr3-{slug}-{key}.osm.pbf"

    # On the Dell the script must work with the existing reach.py during the run.
    monkeypatch.delattr(reach, "regional_cut_path")
    scratch_cache = tmp_path / "identity-check"
    assert precut.precut_jobs(raw, scratch_cache, SLUGS, processed=cache.parent) == {
        slug: (bounds, scratch_cache / "osm" / path.name) for slug, (bounds, path) in jobs.items()
    }


def test_precut_skips_existing(inputs: tuple[Path, Path, pd.DataFrame]) -> None:
    raw, cache, _ = inputs
    precut = load_precut_script()
    existing = reach.regional_cut_path(raw, cache, "corse")
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"completed cut")

    assert list(precut.precut_jobs(raw, cache, SLUGS)) == ["bretagne"]
    assert existing.read_bytes() == b"completed cut"
