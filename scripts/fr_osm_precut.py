"""Prepare the FR-3 regional walk cuts in batches from the national OSM PBF."""

import argparse
import hashlib
import json
from itertools import batched
from pathlib import Path
from tempfile import TemporaryDirectory

from aequitas.core.datastore import data_dir
from aequitas.france import reach
from aequitas.france.constants import REGION_NAME_BY_SLUG
from aequitas.france.reach import Bounds


def precut_jobs(
    raw: Path, cache: Path, slugs: list[str], *, processed: Path | None = None
) -> dict[str, tuple[Bounds, Path]]:
    """Plan missing cuts using the same primary IRIS origins as FR-3."""
    if not slugs:
        return {}
    origins = reach.load_origins(cache.parent if processed is None else processed)
    located = origins.loc[reach.metropolitan(origins)]
    pbf_digest = reach.sha256(raw / "france-latest.osm.pbf")
    cut_path = getattr(reach, "regional_cut_path", None)
    jobs = {}
    for slug in slugs:
        subset = located.loc[located.region.eq(slug)]
        if subset.empty:
            continue
        bounds = reach.routing_bounds(subset)
        if cut_path is None:
            # Reuse the running Dell checkout, which still computes this key inline.
            key_inputs = [pbf_digest, bounds, reach.OSM_WAY_KEYS, reach.OSM_CUT_VERSION]
            cut_key = hashlib.sha256(json.dumps(key_inputs).encode()).hexdigest()
            target = cache / "osm" / f"fr3-{slug}-{cut_key}.osm.pbf"
        else:
            target = cut_path(raw, cache, slug, cut_inputs=(pbf_digest, bounds))
        if not target.exists():
            jobs[slug] = (bounds, target)
    return jobs


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", type=int, default=4, help="Maximum regions per OSM pass")
    parser.add_argument(
        "--region",
        action="append",
        choices=sorted(REGION_NAME_BY_SLUG),
        help="Precut this region. Repeat to select several. Defaults to all regions.",
    )
    parser.add_argument("--cache", type=Path, help="Output cache (default: FR-3 cache)")
    parser.add_argument("--scratch", type=Path, help="OSM work directory (default: CACHE/scratch)")
    args = parser.parse_args()
    if args.batch < 1:
        parser.error("--batch must be positive")

    root = data_dir()
    raw = root / "raw" / "france"
    processed = root / "processed" / "france"
    cache = args.cache or processed / "fr3_cache"
    scratch = args.scratch or cache / "scratch"
    slugs = args.region or sorted(REGION_NAME_BY_SLUG)
    jobs = precut_jobs(raw, cache, slugs, processed=processed)
    if not jobs:
        return

    pbf = raw / "france-latest.osm.pbf"
    osm_cache = cache / "osm"
    osm_cache.mkdir(parents=True, exist_ok=True)
    for batch in batched(jobs.items(), args.batch):
        # Isolate the extractor's .partial files from the running region loop.
        with TemporaryDirectory(dir=osm_cache, prefix=".precut-") as temp:
            staged = {
                slug: (bounds, Path(temp) / target.name)
                for slug, (bounds, target) in batch
                if not target.exists()
            }
            if not staged:
                continue
            reach.extract_osm(pbf, staged, scratch)
            for slug, (_, source) in staged.items():
                _, target = jobs[slug]
                if target.exists():
                    continue
                try:
                    source.replace(target)
                except PermissionError:
                    # On Windows the region loop may have just published and opened it.
                    if not target.is_file():
                        raise


if __name__ == "__main__":
    main()
